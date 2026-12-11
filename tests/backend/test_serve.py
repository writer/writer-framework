import datetime
import json
import mimetypes
from typing import Any

import fastapi
import fastapi.testclient
import pytest
import writer.abstract
import writer.serve
from fastapi import FastAPI

from tests.backend import test_app_dir, test_multiapp_dir


def parse_sse_stream(response):
    """
    Utility function to parse SSE stream into list of (event, data) tuples.
    """
    events = []
    current_event = None
    for line in response.iter_lines():
        if line.startswith("event: "):
            current_event = line[len("event: "):]
        elif line.startswith("data: "):
            data = line[len("data: "):]
            if data == "[DONE]":
                break
            try:
                payload = json.loads(data)
                events.append((current_event, payload))
            except json.JSONDecodeError:
                continue
    return events


def _receive_response_frame(websocket, tracking_id: int) -> bytes:
    """
    Returns the raw frame answering `tracking_id`. Responses must be binary
    frames; only announcements are sent as text.
    """
    while True:
        message = websocket.receive()
        if message.get("text") is not None:
            assert json.loads(message["text"])["messageType"] == "announcement"
            continue
        frame = message["bytes"]
        if json.loads(frame)["trackingId"] == tracking_id:
            return frame


def _reject_constant(constant: str):
    raise ValueError(f"{constant} is not valid JSON")


def _assert_compact_standard_json(frame: bytes) -> Any:
    """
    Parses `frame` as standard JSON and checks it is UTF-8 without whitespace
    separators or escaped non-ASCII characters.
    """
    parsed = json.loads(frame.decode("utf-8"), parse_constant=_reject_constant)
    assert frame == json.dumps(parsed, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return parsed


class TestServe:

    def test_valid(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json"
            })
            assert res.status_code == 200
            session_id = res.json().get("sessionId")
            assert session_id is not None
            with client.websocket_connect("/api/stream") as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {
                        "sessionId": session_id
                    }
                })
                websocket.send_json({
                    "type": "event",
                    "trackingId": 1,
                    "payload": {
                        "type": "wf-number-change",
                        "instancePath": [
                            {"componentId": "root", "instanceNumber": 0}
                        ],
                        "payload": 9
                    }
                })
                a = websocket.receive_bytes()
                assert json.loads(a.decode()).get("messageType") == "eventResponse"
                websocket.close(1000)

    def test_stream_responses_are_compact_utf8_json_bytes(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            session_id = client.post("/api/init", json={
                "proposedSessionId": None
            }).json()["sessionId"]
            with client.websocket_connect("/api/stream") as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {"sessionId": session_id}
                })

                websocket.send_json({"type": "keepAlive", "trackingId": 1, "payload": {}})
                assert _receive_response_frame(websocket, 1) == \
                    b'{"messageType":"keepAliveResponse","trackingId":1,"payload":null}'

                # Text input bound to "b.just_binding"
                websocket.send_json({
                    "type": "event",
                    "trackingId": 2,
                    "payload": {
                        "type": "wf-change",
                        "instancePath": [
                            {"componentId": "5ee24c0d-e09e-4789-a9f9-111d5d581f11", "instanceNumber": 0}
                        ],
                        "payload": "Café ✓ 日本"
                    }
                })
                frame = _receive_response_frame(websocket, 2)
                assert '"+b.just_binding":"Café ✓ 日本"'.encode("utf-8") in frame
                _assert_compact_standard_json(frame)

                # Slider bound to "hue_rotation"; its payload is parsed with float()
                websocket.send_json({
                    "type": "event",
                    "trackingId": 3,
                    "payload": {
                        "type": "wf-number-change",
                        "instancePath": [
                            {"componentId": "ee82e035-cfb2-4d00-95ce-ccbb9eb2dbb9", "instanceNumber": 0}
                        ],
                        "payload": "-Infinity"
                    }
                })
                frame = _receive_response_frame(websocket, 3)
                assert b'"+hue_rotation":null' in frame
                _assert_compact_standard_json(frame)
                websocket.close(1000)

    def test_stream_event_result_keeps_values_from_user_code(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "edit")
        origin = {"Origin": "http://localhost"}
        with fastapi.testclient.TestClient(asgi_app) as client:
            session_id = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers=origin).json()["sessionId"]
            with client.websocket_connect("/api/stream", headers=origin) as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {"sessionId": session_id}
                })
                websocket.send_json({
                    "type": "event",
                    "trackingId": 1,
                    "payload": {
                        "type": "wf-built-run",
                        "handler": "frontend_values",
                        "payload": None
                    }
                })
                frame = _receive_response_frame(websocket, 1)
                assert '"text":"Café ✓"'.encode("utf-8") in frame
                response = _assert_compact_standard_json(frame)
                payload = response["payload"]
                assert payload["result"] == {
                    "ok": True,
                    "result": {
                        "utc_timestamp": "2024-01-02T03:04:05+00:00",
                        "naive_timestamp": "2024-01-02T03:04:05",
                        "text": "Café ✓",
                        "ratio": None,
                    }
                }
                assert {
                    "type": "functionCall",
                    "payload": {
                        "moduleKey": "values",
                        "functionName": "receive",
                        "args": ["2024-01-02T03:04:05+00:00"]
                    }
                } in payload["mail"]
                websocket.close(1000)

    def test_datetime_normalisation_shares_unchanged_values(self) -> None:
        date_free = {
            "rows": [{"id": i, "tags": ["a", "b"], "meta": {"t": "2024-01-02T03:04:05Z"}} for i in range(3)],
            "pair": (1, "2024-01-02T03:04:05+00:00"),
        }
        assert writer.serve._isoformat_aware_datetimes(date_free) is date_free

        utc = datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc)
        naive = datetime.datetime(2024, 1, 2, 3, 4, 5)
        untouched = {"tags": ["a", "b"]}
        payload = {"untouched": untouched, "rows": [{"at": utc, "naive": naive}, {"x": 1}], "pair": (utc,)}
        result = writer.serve._isoformat_aware_datetimes(payload)
        assert result == {
            "untouched": {"tags": ["a", "b"]},
            "rows": [{"at": "2024-01-02T03:04:05+00:00", "naive": naive}, {"x": 1}],
            "pair": ["2024-01-02T03:04:05+00:00"],
        }
        assert result["untouched"] is untouched
        assert result["rows"][1] is payload["rows"][1]
        assert payload["rows"][0]["at"] is utc
        assert payload["pair"] == (utc,)

    def test_bad_session(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            with client.websocket_connect("/api/stream") as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {
                        "sessionId": "bad_session"
                    }
                })
                with pytest.raises(fastapi.WebSocketDisconnect):
                    websocket.receive_bytes()

    def test_session_verifier_header(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json",
                "X-Fail": "yes"
            })
            assert res.status_code == 403

    def test_session_verifier_cookies(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app, cookies={
            "fail_cookie": "yes"
        }) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json"
            })
            assert res.status_code == 403

    def test_session_verifier_pass(self) -> None:
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app, cookies={
            "another_cookie": "yes"
        }) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json",
                "X-Success": "yes"
            })
            assert res.status_code == 200

    def test_serve_javascript_file_with_a_valid_content_type(self) -> None:
        # Arrange
        mimetypes.add_type("text/plain", ".js")

        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            # Acts
            res = client.get("/static/file.js")

            # Assert
            assert res.status_code == 200
            assert res.headers["Content-Type"].startswith("text/javascript")

    def test_multiapp_should_run_the_lifespan_of_all_writer_app(self):
        """
        This test check that multiple Writer Framework applications embedded
        in FastAPI start completely and answer websocket request.
        """
        asgi_app: fastapi.FastAPI = FastAPI(lifespan=writer.serve.lifespan)
        asgi_app.mount("/app1", writer.serve.get_asgi_app(test_multiapp_dir / 'app1', "run"))
        asgi_app.mount("/app2", writer.serve.get_asgi_app(test_multiapp_dir / 'app2', "run"))

        with fastapi.testclient.TestClient(asgi_app) as client:
            # test websocket connection on app1
            with client.websocket_connect("/app1/api/stream") as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {
                        "sessionId": "bad_session"
                    }
                })
                with pytest.raises(fastapi.WebSocketDisconnect):
                    websocket.receive_bytes()

            # test websocket connection on app2
            with client.websocket_connect("/app2/api/stream") as websocket:
                websocket.send_json({
                    "type": "streamInit",
                    "trackingId": 0,
                    "payload": {
                        "sessionId": "bad_session"
                    }
                })
                with pytest.raises(fastapi.WebSocketDisconnect):
                    websocket.receive_bytes()

    def test_server_setup_hook_is_executed_when_its_present_and_enabled(self):
        """
        This test verifies that the server_setup.py hook is executed when the application
        is started with the enable_server_setup=True option.

        """
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(test_app_dir, "run", enable_server_setup=True)
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.get("/probes/healthcheck")
            assert res.status_code == 200
            assert res.text == '"1"'

    def test_server_setup_hook_is_ignored_when_its_disabled(self):
        """
        This test verifies that the server_setup.py hook is not executed
        when the application is started by disabling the server_setup.py hook.

        """
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(test_app_dir, "run", enable_server_setup=False)
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.get("/probes/healthcheck")
            assert res.status_code == 404

    def test_abstract_components(self):
        writer.abstract.register_abstract_template("sectiona", {
            "baseType": "section",
            "writer": {
                "name": "Section A"
            }
        })
        writer.abstract.register_abstract_template("columnb", {
            "baseType": "column",
            "writer": {
                "description": "Cloned Column component"
            }
        })

        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json"
            })
            abstract_templates = res.json().get("abstractTemplates")
            section_a = abstract_templates.get("sectiona")
            column_b = abstract_templates.get("columnb")
            assert section_a.get("writer").get("name") == "Section A"
            assert column_b.get("writer").get("description") == "Cloned Column component"
          
    def test_feature_flags(self):
        """
        This test verifies that feature flags are carried to the frontend.

        """
        asgi_app: fastapi.FastAPI = writer.serve.get_asgi_app(
            test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.post("/api/init", json={
                "proposedSessionId": None
            }, headers={
                "Content-Type": "application/json"
            })
            feature_flags = res.json().get("featureFlags")
            assert set(feature_flags) == {
                "blueprints",
                "flag_one",
                "flag_two",
                "api_trigger",
                "cron_trigger",
                "journal",
                "beforeDeprecationCutoffAbv2",
                "afterDeprecationCutoffAbv2",
            }

    def test_get_cron_triggers_api(self):
        """
        Test that the cron triggers API endpoint returns a list of cron trigger blocks.
        """
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.get("/private/api/cron-triggers")
            assert res.status_code == 200
            cron_triggers = res.json()
            assert isinstance(cron_triggers, list)

            for trigger in cron_triggers:
                assert "id" in trigger and trigger.get("id") is not None
                assert "blueprint_id" in trigger and trigger.get("blueprint_id") is not None
                assert "name" in trigger and trigger.get("name") is not None
                assert "cron_expression" in trigger and trigger.get("cron_expression") is not None
                assert "timezone" in trigger and trigger.get("timezone") is not None

    def test_create_blueprint_job_api(self, monkeypatch):
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        monkeypatch.setenv("WRITER_SECRET_KEY", "abc")
        blueprint_id = "8ffkuce0ermsm9dr"

        with fastapi.testclient.TestClient(asgi_app) as client:
            with client.stream("POST", f"/private/api/blueprint/{blueprint_id}",
                                json={"proposedSessionId": None},
                                headers={"Content-Type": "application/json"}) as response:

                assert response.status_code == 200
                assert response.headers["content-type"] == "text/event-stream; charset=utf-8"

                events = parse_sse_stream(response)

                # Verify we got at least one status event
                status_events = [e for e in events if e[0] == "status"]
                assert len(status_events) > 0

                # Verify terminal event exists
                terminal_events = [e for e in events if e[0] in ["artifact", "error"]]
                assert len(terminal_events) == 1

                event_type, final_payload = terminal_events[0]

                if event_type == "artifact":
                    assert "artifact" in final_payload
                    assert final_payload.get("artifact") == "987127"

    def test_create_blueprint_job_api_error_handling(self, monkeypatch):
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        monkeypatch.setenv("WRITER_SECRET_KEY", "abc")

        with fastapi.testclient.TestClient(asgi_app) as client:
            with client.stream(
                "POST", "/private/api/blueprint/nonexistent",
                json={"proposedSessionId": None},
                headers={"Content-Type": "application/json"}
            ) as response:

                assert response.status_code == 200

                events = parse_sse_stream(response)
                assert len(events) > 0

                event_type, final_payload = events[-1]
                assert event_type == "error"
                assert "msg" in final_payload
                assert "not found" in final_payload["msg"].lower()

    def test_create_blueprint_job_api_streaming_events(self, monkeypatch):
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        monkeypatch.setenv("WRITER_SECRET_KEY", "abc")
        blueprint_id = "8ffkuce0ermsm9dr"

        with fastapi.testclient.TestClient(asgi_app) as client:
            with client.stream(
                "POST", f"/private/api/blueprint/{blueprint_id}",
                json={"proposedSessionId": None},
                headers={"Content-Type": "application/json"}
            ) as response:

                events = parse_sse_stream(response)

                assert len(events) >= 2

                # First event should be "in progress" under "status"
                first_event_type, first_payload = events[0]
                assert first_event_type == "status"
                assert first_payload.get("status") == "in progress"
                assert "created_at" in first_payload

                # Last event should be either artifact or error
                event_type, final_payload = events[-1]
                assert event_type in ["artifact", "error"]

                if event_type == "artifact":
                    assert "artifact" in final_payload
                    assert "finished_at" in final_payload

                if event_type == "error":
                    assert "msg" in final_payload
                    assert "finished_at" in final_payload

    def test_health_endpoint_returns_ok_when_all_processes_running_run_mode(self):
        """
        Test that health endpoint returns {"status": "ok"} when all processes are running in run mode.
        Run mode has 2 processes: main web server and user app process.
        """
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.get("/api/health")
            assert res.status_code == 200
            assert res.json() == {"status": "ok"}

    def test_health_endpoint_returns_ok_when_all_processes_running_edit_mode(self):
        """
        Test that health endpoint returns {"status": "ok"} when all processes are running in edit mode.
        Edit mode has 3 processes: main web server, user app process, and project saver process.
        """
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "edit")
        with fastapi.testclient.TestClient(asgi_app) as client:
            res = client.get("/api/health")
            assert res.status_code == 200
            assert res.json() == {"status": "ok"}

    def test_health_endpoint_returns_error_when_user_app_process_down(self):
        """
        Test that health endpoint returns 503 when user app process is not running.
        """
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "run")
        with fastapi.testclient.TestClient(asgi_app) as client:
            # Kill the user app process
            app_runner = asgi_app.state.app_runner
            if app_runner.app_process is not None:
                app_runner.app_process.terminate()
                app_runner.app_process.join(timeout=2)
            
            res = client.get("/api/health")
            assert res.status_code == 503
            response_json = res.json()
            assert response_json["status"] == "error"
            assert "User app process is not running" in response_json["message"]

    def test_health_endpoint_returns_error_when_project_saver_process_down_edit_mode(self):
        """
        Test that health endpoint returns 503 when project saver process is not running in edit mode.
        """
        asgi_app = writer.serve.get_asgi_app(test_app_dir, "edit")
        with fastapi.testclient.TestClient(asgi_app) as client:
            # Kill the project saver process
            app_runner = asgi_app.state.app_runner
            if app_runner.wf_project_context.write_files_async_process is not None:
                app_runner.wf_project_context.write_files_async_process.terminate()
                app_runner.wf_project_context.write_files_async_process.join(timeout=2)
            
            res = client.get("/api/health")
            assert res.status_code == 503
            response_json = res.json()
            assert response_json["status"] == "error"
            assert "Project saver process is not running" in response_json["message"]
