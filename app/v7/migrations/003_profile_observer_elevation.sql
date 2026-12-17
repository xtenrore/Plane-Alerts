-- Persist resolved observer terrain elevation (meters MSL) on v7 user profiles
-- so Native Web Push users receive full 3D CPA and terrain line-of-sight horizon masking.
ALTER TABLE user_profiles ADD COLUMN elevation_m REAL;
ALTER TABLE user_profiles ADD COLUMN elevation_source TEXT;
ALTER TABLE user_profiles ADD COLUMN elevation_updated_at TEXT;
