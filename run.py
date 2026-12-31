#!/usr/bin/env python
"""Development server entry point for STARS authorisation expiry notification service.

Run with: poetry run python run.py
"""

import uvicorn

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8000,
        reload=True,
        log_level="info",
    )
