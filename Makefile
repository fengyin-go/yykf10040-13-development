.PHONY: install backend frontend test-backend verify-signoff typecheck-frontend build-frontend

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test-backend:
	cd backend && .venv/bin/python -m unittest discover -s tests -v

verify-signoff:
	cd backend && .venv/bin/python scripts/verify_shift_signoff.py

typecheck-frontend:
	cd frontend && npm run typecheck

build-frontend:
	cd frontend && npm run build
