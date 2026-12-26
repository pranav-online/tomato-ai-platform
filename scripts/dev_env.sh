# Source this for local development with fake providers: . scripts/dev_env.sh
export MOCK_PROVIDERS=1 ENABLE_EVAL_HOOKS=1 MOCK_URL=http://127.0.0.1:9001 GATEWAY_URL=http://127.0.0.1:8000
export ADMIN_TOKEN=dev-admin VIEWER_TOKEN=dev-viewer AGENT_API_KEY=tmt_dev_agent EVAL_API_KEY=tmt_dev_evals
export DATABASE_URL=${DATABASE_URL:-postgresql://tomato:tomato@localhost:5432/tomato} REDIS_URL=${REDIS_URL:-redis://localhost:6379/0}
