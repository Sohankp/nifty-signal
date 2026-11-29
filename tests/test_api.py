from fastapi.testclient import TestClient


def test_api_endpoints(monkeypatch):
    monkeypatch.setenv("BACKGROUND_REFRESH", "false")
    monkeypatch.setenv("MOCK_SIM_TIME", "11:00")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as client:
        h = client.get("/health").json()
        assert h["status"] == "ok" and h["stocks_cached"] == 50
        assert h["rule"]["color"]["preset"] == "balanced"
        assert h["rule"]["entry_bias"]["preset"] == "strict"
        assert "fired strategies" in h["rule"]["label"]
        r = client.get("/stocks").json()
        assert len(r["stocks"]) == 50
        assert {s["color"] for s in r["stocks"]} <= {"GREEN", "RED", "GREY"}
        assert r["rule"]["label"] == h["rule"]["label"]
        assert r["rule"]["color"]["denominator"] == "fired_only"
        assert r["rule"]["color"]["majority_pct"] == 0.6
        d = client.get("/stocks/reliance").json()
        assert d["symbol"] == "RELIANCE" and len(d["strategies"]) == 14
        assert client.get("/stocks/NOPE").status_code == 404
        assert client.post("/refresh").json()["symbols"] == 50
    get_settings.cache_clear()


def test_frontend_served(monkeypatch):
    monkeypatch.setenv("BACKGROUND_REFRESH", "false")
    monkeypatch.setenv("MOCK_SIM_TIME", "11:00")
    from app.config import get_settings
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        body = r.text
        assert "Nifty 50 option signals" in body
        assert 'src="app.js"' in body
        assert 'id="rule-line"' in body
        js = client.get("/app.js")
        css = client.get("/styles.css")
        assert js.status_code == 200 and "resolveApiBase" in js.text
        assert css.status_code == 200 and "--bg" in css.text
        # CORS: default CORS_ORIGINS=* should echo the request origin
        cors = client.get("/health", headers={"Origin": "http://localhost:8080"})
        assert cors.headers.get("access-control-allow-origin") in {"*", "http://localhost:8080"}
    get_settings.cache_clear()
