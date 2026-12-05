CREATE USER become_immortal WITH PASSWORD 'become_immortal';
CREATE DATABASE become_immortal OWNER become_immortal;
CREATE USER temporal WITH PASSWORD 'temporal';
ALTER USER temporal CREATEDB;
\connect become_immortal
CREATE EXTENSION IF NOT EXISTS vector;
