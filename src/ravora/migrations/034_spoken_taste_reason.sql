-- Only a short, directly voiced reason that matches the public taste vocabulary.
ALTER TABLE ray_spoken_tastes ADD COLUMN reason TEXT NOT NULL DEFAULT '';
