from fastapi import FastAPI

app = FastAPI(title="Payment Orchestration Layer")


@app.get("/health")
def health_check():
    return {"status": "ok"}
