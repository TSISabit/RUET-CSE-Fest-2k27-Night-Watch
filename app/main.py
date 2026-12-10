import json
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.validation import validate_event_structure
from app.engine import NightWatchEngine

load_dotenv()

app = FastAPI(title="Night Watch Rule Engine - Byte City Bank", version="1.0.0")
engine = NightWatchEngine()


@app.get("/health")
async def health():
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request):
    try:
        raw_bytes = await request.body()
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    if type(payload) is not dict:
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    val_err = validate_event_structure(payload)
    if val_err is not None:
        return JSONResponse(status_code=400, content={"error": val_err})

    status_code, response_body = await engine.handle_event(payload)
    return JSONResponse(status_code=status_code, content=response_body)