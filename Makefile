.PHONY: tour tour-reset police webcam-bridge webcam-bridge-bg webcam-bridge-stop setup demo test backend pipeline frontend ingest run all stop docker-build docker-up docker-down docker-logs docker-admin db-up db-down db-copy train-weapon weapon-compare weapon-experiments weapon-table

setup:
	./scripts/setup.sh

demo: run

run all:
	./run.sh $(ARGS)

# run.sh first (its trap stops the pipeline supervisor), then the pipeline itself (it records its
# pid in .run/pipeline.lock), then whatever still holds the ports. Ports alone left pipelines running.
stop:
	@if [ -f .run/run.pid ]; then kill $$(cat .run/run.pid) 2>/dev/null || true; rm -f .run/run.pid; fi
	@if [ -s .run/pipeline.lock ]; then \
	  pid=$$(cat .run/pipeline.lock); \
	  if kill -0 $$pid 2>/dev/null; then kill $$pid 2>/dev/null; sleep 3; kill -9 $$pid 2>/dev/null || true; fi; \
	fi
	@for port in 8000 5173; do \
	  lsof -tiTCP:$$port -sTCP:LISTEN 2>/dev/null | xargs kill -9 2>/dev/null || true; \
	done
	@echo "Stopped run.sh, the pipeline and processes on :8000 and :5173"

test:
	pytest tests/unit/ -v

backend:
	uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000

pipeline:
	python main.py --video data/demo/clips/sample.mp4

frontend:
	cd frontend && npm run dev

ingest:
	python scripts/ingest_watchlist.py

# A small realistic day of data so every feature shows (paths on the map, associates, plates…)
tour:
	python scripts/seed_feature_tour.py

tour-reset:
	python scripts/seed_feature_tour.py --reset

police:
	python scripts/seed_police.py

# ---- Docker (full stack: Postgres, Redis, API, AI pipeline, dashboard) ----
docker-build:
	docker compose build

docker-up:
	./scripts/docker-up.sh

docker-down: webcam-bridge-stop
	docker compose down

docker-logs:
	docker compose logs -f --tail=100

# Lost the admin password? Reset it inside the running container:
docker-admin:
	docker compose exec backend docker/entrypoint.sh python scripts/seed_demo.py --reset-password

# Stream the host webcam over HTTP so the Docker pipeline can read it (source: 0).
# The bridge needs OpenCV: use the project venv when there is one.
BRIDGE_PY := $(shell [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3)

webcam-bridge:
	$(BRIDGE_PY) scripts/webcam_bridge.py

# Background bridge for Docker: starts once, no-op if already serving on :8090.
webcam-bridge-bg:
	@if lsof -tiTCP:8090 -sTCP:LISTEN >/dev/null 2>&1; then echo "webcam bridge already running"; \
	else mkdir -p logs && nohup $(BRIDGE_PY) scripts/webcam_bridge.py > logs/webcam_bridge.log 2>&1 & \
	echo "webcam bridge started (logs/webcam_bridge.log)"; fi

webcam-bridge-stop:
	@lsof -tiTCP:8090 -sTCP:LISTEN 2>/dev/null | xargs kill 2>/dev/null || true
	@[ ! -f logs/webcam_bridge.pid ] || { kill $$(cat logs/webcam_bridge.pid) 2>/dev/null; rm -f logs/webcam_bridge.pid; }

# PostgreSQL for local runs (needs Docker): see docker/compose.local-db.yml for the .env lines.
db-up:
	docker compose -f docker-compose.yml -f docker/compose.local-db.yml up -d db

db-down:
	docker compose -f docker-compose.yml -f docker/compose.local-db.yml stop db

# Copy the local SQLite data into the database in DATABASE_URL (once, after db-up).
db-copy:
	.venv/bin/python scripts/copy_database.py --to "$$DATABASE_URL"


# Weapon model v2 (3 classes, own-camera sessions): takes about an hour on the M2; run on AC power
# with the pipeline stopped. Then `make weapon-compare` scores old vs new on the held-out images.
train-weapon:
	.venv/bin/python -m training.build_weapon_dataset --overwrite
	.venv/bin/python -m training.train_detector --data datasets/weapons_v2 --config training/configs/weapon_v2.yaml --install models/weapon_yolo_v2.pt 2>&1 | tee logs/weapon_train_v2.out

weapon-compare:
	.venv/bin/python -m training.evaluate_weapons models/weapon_yolo.pt models/weapon_yolo_v2.pt --data datasets/weapons_v2 --json logs/weapon_compare.json

# Weapon detector experiments B1-B2, E1-E8 (docs/WEAPON_DETECTOR.md). Hours on a GPU: run on Kaggle / Colab.
weapon-experiments:
	.venv/bin/python -m training.experiments build
	.venv/bin/python -m training.experiments run all 2>&1 | tee logs/weapon_experiments.out

weapon-table:
	.venv/bin/python -m training.experiments table
