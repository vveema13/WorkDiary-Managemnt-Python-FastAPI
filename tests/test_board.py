"""Week board."""
from datetime import timedelta

from fastapi.testclient import TestClient

from workdiary import auth, board, db, milestones, tasks
from workdiary.web import app

from conftest import signed_in


def test_week_columns(conn):
    t0 = tasks.today()
    mon = board.week_start(t0)
    old = tasks.add_task(conn, "Left over", plan_date=(mon - timedelta(days=3)).isoformat())
    here = tasks.add_task(conn, "This week", plan_date=t0.isoformat())
    fin = tasks.add_task(conn, "Finished", plan_date=(mon - timedelta(days=10)).isoformat())
    tasks.set_status(conn, fin, "done")
    gone = tasks.add_task(conn, "Dropped one", plan_date=t0.isoformat())
    tasks.set_status(conn, gone, "dropped")
    milestones.add(conn, here, "UAT")
    m = milestones.for_task(conn, here)[0]
    milestones.edit(conn, m["id"], target_date=t0.isoformat())
    wk = board.week(conn, t0)
    assert wk.start == mon and wk.has_today and len(wk.columns) == 7
    col = next(c for c in wk.columns if c.is_today)
    assert [t["id"] for t in col.open] == [here] and [t["id"] for t in col.done] == [fin]   # done → day finished
    assert [t["id"] for t in wk.earlier] == [old]
    assert [m["title"] for m in col.targets] == ["UAT"]
    assert all(t["id"] != gone for c in wk.columns for t in c.open + c.done)
    past = board.week(conn, t0 - timedelta(days=14))
    assert past.earlier is None and not past.has_today


def test_board_page_and_drag_move():
    t0 = tasks.today()
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Draggable"})
        page = client.get("/week").text
        assert "Week board" in page and 'draggable="true"' in page and 'data-drop data-day="%s"' % t0.isoformat() in page
        assert 'href="/week" class="on"' in page
        later = (t0 + timedelta(days=2)).isoformat()
        r = client.post("/week/move", data={"task_id": 1, "to": later})
        assert r.json()["ok"] and "moved to" in r.json()["msg"]
        with db.get_db(1) as c:
            assert tasks.get_task(c, 1)["plan_date"] == later
        r = client.post("/week/move", data={"task_id": 1, "to": (t0 - timedelta(days=1)).isoformat()})
        assert r.status_code == 400 and "past day" in r.json()["msg"]
        r = client.post("/week/move", data={"task_id": 1, "to": "nope"})
        assert r.status_code == 400
        client.post("/task/1/status", data={"status": "done"})
        assert client.post("/week/move", data={"task_id": 1, "to": later}).status_code == 400
        assert client.get(f"/week?start={(t0 - timedelta(days=21)).isoformat()}").status_code == 200
        assert client.get("/week?start=garbage").status_code == 200
        # add from a column
        client.post("/capture", data={"text": "From the board", "day": later, "next": "/week"})
        with db.get_db(1) as c:
            assert tasks.rows(c, "SELECT plan_date FROM tasks WHERE title = 'From the board'")[0]["plan_date"] == later


def test_board_is_private():
    with signed_in(TestClient(app)) as client:
        client.post("/capture", data={"text": "Owner secret plan"})
    with db.get_db() as c:
        asha = auth.create_user(c, "asha@example.com", "Asha", "asha-pass-1")
        auth.approve(c, asha, 1)
    with signed_in(TestClient(app), "asha@example.com", "asha-pass-1") as client:
        assert "Owner secret plan" not in client.get("/week").text
        r = client.post("/week/move", data={"task_id": 1, "to": tasks.today().isoformat()})
        assert r.status_code == 404
    with db.get_db(1) as c:
        assert tasks.get_task(c, 1)["plan_date"] == tasks.today().isoformat()
