import uvicorn

from agentsearch.config import settings

if __name__ == "__main__":
    uvicorn.run("agentsearch.api.app:app", host=settings().api_host, port=settings().api_port, log_level="info")
