CREATE TABLE entries (
  id bigserial PRIMARY KEY,
  owner text NOT NULL,
  cents bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
