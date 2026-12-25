-- 003_admin_email.sql — the address that may give a user admin rights.
--
-- `users.email` is for display: it can come from another claim than `email`,
-- or be unverified. API tokens carry no claims, so what the sign-in accepted
-- is stored here, and tokens are judged by this column alone. Every sign-in
-- rewrites it. NULL (also for every row from before) gives no admin right.

ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_email TEXT;
