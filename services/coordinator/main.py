import httpx
from fastapi import FastAPI

app = FastAPI()

SERVICES = {
    "shop": "http://shop:8000",
    "delivery": "http://delivery:8000",
}


@app.get("/health")
def health():
    return {"service": "coordinator", "status": "running"}


@app.delete("/users/{user_id}")
def delete_user(user_id: int):
    results = {}

    with httpx.Client(timeout=5.0) as client:
        for name, address in SERVICES.items():
            try:
                response = client.delete(
                    f"{address}/users/{user_id}"
                )
                response.raise_for_status()
                results[name] = {"status": "completed"}

            except httpx.HTTPError as error:
                results[name] = {
                    "status": "failed",
                    "error": str(error),
                }

    complete = all(
        result["status"] == "completed"
        for result in results.values()
    )

    return {
        "user_id": user_id,
        "status": "completed" if complete else "partial",
        "services": results,
    }