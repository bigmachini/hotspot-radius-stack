-- Example hotspot plans as RADIUS groups. Edit or delete to suit.
-- A paying customer gets: a radcheck row (password + Expiration) and a radusergroup row.
-- Mikrotik-Rate-Limit format: "rx/tx" from the router's view = "upload/download".

INSERT INTO radgroupreply (groupname, attribute, op, value) VALUES
  ('plan_1hr',  'Mikrotik-Rate-Limit', ':=', '2M/5M'),
  ('plan_1hr',  'Session-Timeout',     ':=', '3600'),
  ('plan_1hr',  'Acct-Interim-Interval', ':=', '300'),
  ('plan_24hr', 'Mikrotik-Rate-Limit', ':=', '3M/8M'),
  ('plan_24hr', 'Acct-Interim-Interval', ':=', '300'),
  ('plan_7day', 'Mikrotik-Rate-Limit', ':=', '3M/10M'),
  ('plan_7day', 'Acct-Interim-Interval', ':=', '300');

-- Devices per login: Django adds a Port-Limit row to each plan's group (Plan.devices), which
-- MikroTik uses instead of the hotspot user profile's shared-users.

-- Example of what the backend writes after a successful M-Pesa payment (do NOT keep as-is):
-- INSERT INTO radcheck (username, attribute, op, value) VALUES
--   ('254712345678', 'Cleartext-Password', ':=', 'X7K2P9'),
--   ('254712345678', 'Expiration',         ':=', '06 Dec 2026 10:30:00 EAT');
-- INSERT INTO radusergroup (username, groupname, priority) VALUES ('254712345678', 'plan_24hr', 1);
