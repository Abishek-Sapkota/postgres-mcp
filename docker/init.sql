-- Demo data. The password is for local use only.
CREATE SCHEMA shop;

CREATE TABLE shop.customers (
    id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL
);

CREATE TABLE shop.orders (
    id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_id int NOT NULL REFERENCES shop.customers (id),
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX orders_customer_idx ON shop.orders (customer_id);

INSERT INTO shop.customers (name) VALUES ('Ada'), ('Grace'), ('Linus');
INSERT INTO shop.orders (customer_id, total) VALUES (1, 19.90), (1, 5.00), (2, 42.50);

CREATE ROLE mcp_reader LOGIN PASSWORD 'mcp_reader';
GRANT CONNECT ON DATABASE demo TO mcp_reader;
GRANT USAGE ON SCHEMA shop TO mcp_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA shop TO mcp_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA shop GRANT SELECT ON TABLES TO mcp_reader;
