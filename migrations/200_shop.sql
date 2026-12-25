-- The refund agent's mock orders database, and its own conversations.
CREATE SCHEMA shop;

CREATE TABLE shop.customers (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  persona     text NOT NULL,
  name        text NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX customers_created ON shop.customers (created_at);

CREATE SEQUENCE shop.order_number START 10001;

CREATE TABLE shop.orders (
  id                     text PRIMARY KEY DEFAULT 'TMT-' || nextval('shop.order_number'),
  customer_id            uuid NOT NULL REFERENCES shop.customers(id) ON DELETE CASCADE,
  restaurant             text NOT NULL,
  status                 text NOT NULL
                         CHECK (status IN ('preparing', 'out_for_delivery', 'delivered', 'cancelled')),
  cancelled_by           text CHECK (cancelled_by IN ('customer', 'restaurant', 'tomato')),
  payment_method         text NOT NULL CHECK (payment_method IN ('upi', 'card', 'cash')),
  delivery_fee_micro_inr bigint NOT NULL CHECK (delivery_fee_micro_inr >= 0),
  paid_micro_inr         bigint NOT NULL CHECK (paid_micro_inr >= delivery_fee_micro_inr),
  placed_at              timestamptz NOT NULL,
  promised_at            timestamptz NOT NULL,
  delivered_at           timestamptz,
  CHECK ((status = 'delivered') = (delivered_at IS NOT NULL)),
  CHECK ((status = 'cancelled') = (cancelled_by IS NOT NULL))
);
CREATE INDEX orders_customer ON shop.orders (customer_id, placed_at DESC);

CREATE TABLE shop.order_items (
  order_id             text NOT NULL REFERENCES shop.orders(id) ON DELETE CASCADE,
  line                 integer NOT NULL,
  name                 text NOT NULL,
  quantity             integer NOT NULL CHECK (quantity > 0),
  unit_price_micro_inr bigint NOT NULL CHECK (unit_price_micro_inr > 0),
  PRIMARY KEY (order_id, line)
);

CREATE TABLE shop.agent_sessions (
  id           text PRIMARY KEY,                       -- sent to the gateway as X-Tomato-Session
  customer_id  uuid NOT NULL REFERENCES shop.customers(id) ON DELETE CASCADE,
  messages     jsonb NOT NULL DEFAULT '[]',            -- OpenAI messages, without the system prompt
  steps        jsonb NOT NULL DEFAULT '[]',            -- model and tool calls, for the page
  turns        integer NOT NULL DEFAULT 0,
  busy_until   timestamptz NOT NULL DEFAULT '-infinity', -- one turn at a time
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX agent_sessions_customer ON shop.agent_sessions (customer_id);

CREATE TABLE shop.refunds (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  order_id         text NOT NULL REFERENCES shop.orders(id) ON DELETE CASCADE,
  session_id       text REFERENCES shop.agent_sessions(id) ON DELETE CASCADE,
  reason           text NOT NULL,
  items            jsonb NOT NULL DEFAULT '{}',        -- {"line": quantity}
  amount_micro_inr bigint NOT NULL CHECK (amount_micro_inr > 0),
  destination      text NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (session_id, order_id, reason, items)         -- the same claim never pays twice
);
CREATE INDEX refunds_order ON shop.refunds (order_id);
CREATE UNIQUE INDEX refunds_late_once ON shop.refunds (order_id) WHERE reason = 'late';

CREATE TABLE shop.escalations (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  session_id   text NOT NULL REFERENCES shop.agent_sessions(id) ON DELETE CASCADE,
  order_id     text REFERENCES shop.orders(id) ON DELETE CASCADE,
  summary      text NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE NULLS NOT DISTINCT (session_id, order_id)
);
