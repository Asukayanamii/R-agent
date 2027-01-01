from fastapi.testclient import TestClient

from app.container import get_service
from app.plugins.builtin.tasks.task_center import root_of


def test_preferences(app, tmp_path):
    with TestClient(app) as client:
        c = get_service().center
        root = root_of(tmp_path)
        api = "/chat/tasks/extensions/preferences"

        def action(verb, **data):
            return client.post(
                api, json=dict(workspace=root, confirm=True, verb=verb, body=data)
            ).status_code

        client.portal.call(c.services("preferences").add, c, root, "thread", "first")
        assert "first" not in client.portal.call(c.prompt, root)
        key = client.get(api, params=dict(workspace=root)).json()["data"]["lab"][0]["id"]
        assert action("allow", id=key) == 200
        assert "first" in client.portal.call(c.prompt, root)
        assert "first" not in client.portal.call(c.prompt, str(tmp_path.parent))
        assert action("freeze", id=key) == 200
        assert action("edit", id=key, value="new") == 400
        assert action("thaw", id=key) == 200
        assert action("edit", id=key, value="new") == 200
        assert "new" not in client.portal.call(c.prompt, root)
