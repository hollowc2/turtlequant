import json
import re
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = json.loads((ROOT / "grafana/dashboards/turtlequant.json").read_text())


def _panels(panels: list[dict]) -> Iterator[dict]:
    for panel in panels:
        yield panel
        yield from _panels(panel.get("panels", []))


def test_every_queried_turtlequant_metric_is_exported():
    exporter = (ROOT / "scripts/grafana_exporter.py").read_text()
    exported = set(re.findall(r'"(turtlequant_[a-z0-9_]+)"', exporter))
    queried = {
        name
        for panel in _panels(DASHBOARD["panels"])
        for target in panel.get("targets", [])
        for name in re.findall(r"turtlequant_[a-z0-9_]+", target["expr"])
    }
    assert queried
    assert queried - exported == set()


def test_dashboard_keeps_its_uid_and_documented_rows():
    assert DASHBOARD["uid"] == "turtlequant-monitor"
    rows = [panel["title"] for panel in DASHBOARD["panels"] if panel["type"] == "row"]
    assert rows == [
        "Status & Safety",
        "Portfolio",
        "Open Positions",
        "Trade Performance",
        "Position Breakdown & Lifecycle",
        "Execution & Order Health",
        "Scan Quality",
        "Research Capture & Ops",
    ]


def test_dashboard_defaults_to_live_strategy():
    strategy = next(
        variable for variable in DASHBOARD["templating"]["list"] if variable["name"] == "strategy"
    )
    assert strategy["current"]["value"] == "turtlequant-live"
    assert [option["value"] for option in strategy["options"] if option.get("selected")] == [
        "turtlequant-live"
    ]
    assert [option["value"] for option in strategy["options"]] == ["turtlequant-live"]
    assert "Shadow" not in strategy["query"]


def test_panel_ids_are_unique_and_rows_do_not_overlap():
    panels = list(_panels(DASHBOARD["panels"]))
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    cells = set()
    for panel in DASHBOARD["panels"]:
        pos = panel["gridPos"]
        for x in range(pos["x"], pos["x"] + pos["w"]):
            for y in range(pos["y"], pos["y"] + pos["h"]):
                assert (x, y) not in cells, panel["title"]
                cells.add((x, y))


def _row(title: str) -> dict:
    return next(panel for panel in DASHBOARD["panels"] if panel["type"] == "row" and panel["title"] == title)


def test_collapsed_rows_own_their_children_and_visible_rows_do_not():
    for title in (
        "Position Breakdown & Lifecycle",
        "Execution & Order Health",
        "Scan Quality",
        "Research Capture & Ops",
    ):
        row = _row(title)
        assert row["collapsed"] is True
        assert row["panels"]
    for title in (
        "Status & Safety",
        "Portfolio",
        "Open Positions",
        "Trade Performance",
    ):
        row = _row(title)
        assert row["collapsed"] is False
        assert row["panels"] == []


def test_every_panel_and_target_uses_the_dashboard_datasource():
    datasource = {"type": "prometheus", "uid": "prometheus"}
    for panel in _panels(DASHBOARD["panels"]):
        assert panel["datasource"] == datasource, panel["title"]
        assert all(target["datasource"] == datasource for target in panel.get("targets", [])), panel["title"]


def test_current_state_panels_use_instant_queries():
    panels = {panel["id"]: panel for panel in _panels(DASHBOARD["panels"])}
    for panel_id in (2, 3, 4, 5, 6, 7, 14, 31, 32, 33, 34, 41, 42, 51, 52, 53, 54, 58, 61, 62, 63, 64, 65, 66, 71, 72, 73, 74, 75, 76):
        for target in panels[panel_id]["targets"]:
            assert target["instant"] is True, panels[panel_id]["title"]
            assert target["range"] is False, panels[panel_id]["title"]


def test_net_delta_barchart_excludes_time_and_uses_asset_axis():
    panel = next(panel for panel in _panels(DASHBOARD["panels"]) if panel["id"] == 42)
    assert panel["options"]["xField"] == "Asset"
    organize = next(transform for transform in panel["transformations"] if transform["id"] == "organize")
    assert organize["options"]["excludeByName"]["Time"] is True
    assert organize["options"]["renameByName"] == {"asset": "Asset", "Value": "Net delta"}
