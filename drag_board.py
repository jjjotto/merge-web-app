"""Zero-dependency drag-and-drop reorder & lane-organizer components using st.components.v2."""

from __future__ import annotations

from typing import Any

import streamlit as st

_HTML = '<div class="db-root"></div>'

_CSS = """
:host {
  display: block;
  font-family: var(--st-font, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif);
  color: var(--st-text-color, inherit);
}
*, *::before, *::after {
  box-sizing: border-box;
}
.db-root {
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: 100%;
  user-select: none;
}
.db-label-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.db-label {
  font-size: 0.875rem;
  font-weight: 500;
  color: var(--st-text-color, inherit);
  margin: 0;
}
.db-help {
  font-size: 0.75rem;
  opacity: 0.72;
}
.db-board {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
}
@media (max-width: 680px) {
  .db-board {
    grid-template-columns: 1fr;
  }
}
.db-lane {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border-radius: 8px;
  border: 1px solid var(--st-border-color, rgba(128, 128, 128, 0.3));
  background: var(--st-secondary-background-color, rgba(128, 128, 128, 0.08));
  min-height: 78px;
  transition: border-color 120ms ease, background 120ms ease;
}
.db-lane.drag-over {
  border-color: var(--st-primary-color, #ff4b4b);
  border-style: dashed;
  background: rgba(255, 75, 75, 0.08);
}
.db-lane-header {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 2px;
}
.db-lane-title {
  font-size: 0.82rem;
  font-weight: 600;
  display: flex;
  align-items: center;
  gap: 6px;
}
.db-lane-count {
  font-size: 0.7rem;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.22);
}
.db-lane-sub {
  font-size: 0.72rem;
  opacity: 0.7;
}
.db-list {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  min-height: 36px;
  padding: 2px 0;
  position: relative;
}
.db-single-lane {
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--st-border-color, rgba(128, 128, 128, 0.3));
  background: var(--st-secondary-background-color, rgba(128, 128, 128, 0.08));
}
.db-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 100%;
  padding: 4px 8px;
  border-radius: 6px;
  font-size: 0.8rem;
  line-height: 1.3;
  cursor: grab;
  border: 1px solid var(--st-border-color, rgba(128, 128, 128, 0.32));
  background: var(--st-background-color, rgba(255, 255, 255, 0.06));
  color: var(--st-text-color, inherit);
  transition: transform 80ms ease, opacity 80ms ease, box-shadow 80ms ease;
}
.db-pill:hover {
  border-color: var(--st-primary-color, #ff4b4b);
}
.db-pill:active {
  cursor: grabbing;
}
.db-pill.accent {
  background: var(--st-primary-color, #ff4b4b);
  border-color: var(--st-primary-color, #ff4b4b);
  color: #ffffff;
}
.db-pill.dragging {
  opacity: 0.35;
  transform: scale(0.97);
}
.db-pill.drop-before {
  box-shadow: -3px 0 0 0 var(--st-primary-color, #ff4b4b);
}
.db-pill.drop-after {
  box-shadow: 3px 0 0 0 var(--st-primary-color, #ff4b4b);
}
.db-grip {
  font-size: 0.78rem;
  opacity: 0.6;
  letter-spacing: -2px;
  padding-right: 2px;
  flex-shrink: 0;
}
.db-pill.accent .db-grip {
  opacity: 0.8;
}
.db-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 300px;
}
.db-badge {
  font-size: 0.66rem;
  font-weight: 600;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(128, 128, 128, 0.22);
  color: inherit;
  flex-shrink: 0;
}
.db-pill.accent .db-badge {
  background: rgba(255, 255, 255, 0.24);
  color: #ffffff;
}
.db-badge-first {
  font-size: 0.64rem;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--st-primary-color, #ff4b4b);
  color: #ffffff;
  flex-shrink: 0;
}
.db-move-btn {
  appearance: none;
  border: none;
  background: transparent;
  color: inherit;
  opacity: 0.68;
  cursor: pointer;
  padding: 0 3px;
  font-size: 0.82rem;
  line-height: 1;
  border-radius: 3px;
  flex-shrink: 0;
}
.db-move-btn:hover {
  opacity: 1;
  background: rgba(128, 128, 128, 0.28);
}
.db-pill.accent .db-move-btn:hover {
  background: rgba(255, 255, 255, 0.25);
}
.db-empty {
  font-size: 0.75rem;
  opacity: 0.52;
  font-style: italic;
  padding: 4px 2px;
}
"""

_JS = r"""
export default function(component) {
  const { data, setStateValue, parentElement } = component;
  const root = parentElement.querySelector(".db-root");
  if (!root || !data) return;

  const mode = data.mode || "board";
  const badges = data.badges || {};
  const badgeFirst = data.badgeFirst || null;
  const state = {};
  for (const lane of data.lanes || []) {
    state[lane.id] = Array.isArray(lane.items) ? [...lane.items] : [];
  }

  let dragItem = null; // { laneId, index, value }

  function emitState() {
    if (mode === "single") {
      const onlyLane = (data.lanes && data.lanes[0]) ? data.lanes[0].id : "items";
      setStateValue("lanes", [...(state[onlyLane] || [])]);
    } else {
      const payload = {};
      for (const lane of data.lanes || []) {
        payload[lane.id] = [...(state[lane.id] || [])];
      }
      setStateValue("lanes", payload);
    }
  }

  function clearDropIndicators() {
    root.querySelectorAll(".drop-before, .drop-after, .drag-over").forEach((el) => {
      el.classList.remove("drop-before", "drop-after", "drag-over");
    });
  }

  function moveItem(fromLane, fromIdx, toLane, toIdx) {
    if (!state[fromLane] || !state[toLane]) return;
    if (fromIdx < 0 || fromIdx >= state[fromLane].length) return;
    const [val] = state[fromLane].splice(fromIdx, 1);
    let insertIdx = toIdx;
    if (fromLane === toLane && fromIdx < toIdx) {
      insertIdx = Math.max(0, toIdx - 1);
    }
    insertIdx = Math.max(0, Math.min(insertIdx, state[toLane].length));
    state[toLane].splice(insertIdx, 0, val);
    render();
    emitState();
  }

  function quickTransfer(fromLane, fromIdx, toLane) {
    if (!state[fromLane] || !state[toLane]) return;
    if (fromIdx < 0 || fromIdx >= state[fromLane].length) return;
    const [val] = state[fromLane].splice(fromIdx, 1);
    state[toLane].push(val);
    render();
    emitState();
  }

  function buildPill(laneDef, item, idx) {
    const pill = document.createElement("div");
    pill.className = "db-pill" + (laneDef.accent ? " accent" : "");
    pill.draggable = true;
    pill.title = item;
    pill.dataset.lane = laneDef.id;
    pill.dataset.index = String(idx);

    const grip = document.createElement("span");
    grip.className = "db-grip";
    grip.textContent = "⋮⋮";
    grip.setAttribute("aria-hidden", "true");
    pill.appendChild(grip);

    if (mode === "single" && badgeFirst && idx === 0) {
      const bf = document.createElement("span");
      bf.className = "db-badge-first";
      bf.textContent = badgeFirst;
      pill.appendChild(bf);
    }

    const text = document.createElement("span");
    text.className = "db-text";
    text.textContent = item;
    pill.appendChild(text);

    if (badges && Object.prototype.hasOwnProperty.call(badges, item)) {
      const badge = document.createElement("span");
      badge.className = "db-badge";
      badge.textContent = String(badges[item]);
      pill.appendChild(badge);
    }

    if (mode === "board" && laneDef.transferTo) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "db-move-btn";
      btn.textContent = laneDef.transferSymbol || "→";
      btn.title = laneDef.transferTitle || "Move to other lane";
      btn.setAttribute("aria-label", laneDef.transferTitle || "Move item");
      btn.addEventListener("mousedown", (e) => e.stopPropagation());
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        quickTransfer(laneDef.id, idx, laneDef.transferTo);
      });
      pill.appendChild(btn);
    }

    pill.addEventListener("dragstart", (e) => {
      dragItem = { laneId: laneDef.id, index: idx, value: item };
      pill.classList.add("dragging");
      if (e.dataTransfer) {
        e.dataTransfer.effectAllowed = "move";
        try {
          e.dataTransfer.setData("text/plain", item);
        } catch (_err) {
          // Ignore browsers rejecting setData
        }
      }
    });

    pill.addEventListener("dragend", () => {
      dragItem = null;
      pill.classList.remove("dragging");
      clearDropIndicators();
    });

    pill.addEventListener("dragover", (e) => {
      if (!dragItem) return;
      e.preventDefault();
      e.stopPropagation();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      clearDropIndicators();
      const rect = pill.getBoundingClientRect();
      const isAfter = e.clientX > rect.left + rect.width / 2;
      pill.classList.add(isAfter ? "drop-after" : "drop-before");
      const laneEl = pill.closest(".db-lane");
      if (laneEl) laneEl.classList.add("drag-over");
    });

    pill.addEventListener("drop", (e) => {
      if (!dragItem) return;
      e.preventDefault();
      e.stopPropagation();
      const rect = pill.getBoundingClientRect();
      const isAfter = e.clientX > rect.left + rect.width / 2;
      const targetIdx = idx + (isAfter ? 1 : 0);
      const src = dragItem;
      dragItem = null;
      clearDropIndicators();
      if (src.laneId === laneDef.id && (src.index === targetIdx || src.index + 1 === targetIdx)) {
        return;
      }
      moveItem(src.laneId, src.index, laneDef.id, targetIdx);
    });

    return pill;
  }

  function wireLaneDrop(laneEl, laneDef) {
    laneEl.addEventListener("dragover", (e) => {
      if (!dragItem) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
      clearDropIndicators();
      laneEl.classList.add("drag-over");
    });

    laneEl.addEventListener("dragleave", (e) => {
      if (!laneEl.contains(e.relatedTarget)) {
        laneEl.classList.remove("drag-over");
      }
    });

    laneEl.addEventListener("drop", (e) => {
      if (!dragItem) return;
      e.preventDefault();
      const src = dragItem;
      dragItem = null;
      clearDropIndicators();
      const targetLen = (state[laneDef.id] || []).length;
      if (src.laneId === laneDef.id && src.index === targetLen - 1) {
        return;
      }
      moveItem(src.laneId, src.index, laneDef.id, targetLen);
    });
  }

  function render() {
    root.textContent = "";

    if (data.label || data.helpText) {
      const labelRow = document.createElement("div");
      labelRow.className = "db-label-row";
      if (data.label) {
        const lbl = document.createElement("div");
        lbl.className = "db-label";
        lbl.textContent = data.label;
        labelRow.appendChild(lbl);
      }
      if (data.helpText) {
        const help = document.createElement("span");
        help.className = "db-help";
        help.textContent = data.helpText;
        labelRow.appendChild(help);
      }
      root.appendChild(labelRow);
    }

    if (mode === "single") {
      const laneDef = data.lanes[0];
      const items = state[laneDef.id] || [];
      const laneEl = document.createElement("div");
      laneEl.className = "db-lane db-single-lane";
      const listEl = document.createElement("div");
      listEl.className = "db-list";
      if (items.length === 0) {
        const empty = document.createElement("span");
        empty.className = "db-empty";
        empty.textContent = "No items";
        listEl.appendChild(empty);
      } else {
        items.forEach((item, idx) => {
          listEl.appendChild(buildPill(laneDef, item, idx));
        });
      }
      laneEl.appendChild(listEl);
      wireLaneDrop(laneEl, laneDef);
      root.appendChild(laneEl);
      return;
    }

    const board = document.createElement("div");
    board.className = "db-board";
    for (const laneDef of data.lanes || []) {
      const items = state[laneDef.id] || [];
      const laneEl = document.createElement("div");
      laneEl.className = "db-lane";
      laneEl.dataset.lane = laneDef.id;

      const header = document.createElement("div");
      header.className = "db-lane-header";
      const titleWrap = document.createElement("div");
      titleWrap.className = "db-lane-title";
      const titleText = document.createElement("span");
      titleText.textContent = laneDef.title || laneDef.id;
      const countBadge = document.createElement("span");
      countBadge.className = "db-lane-count";
      countBadge.textContent = String(items.length);
      titleWrap.appendChild(titleText);
      titleWrap.appendChild(countBadge);
      header.appendChild(titleWrap);
      laneEl.appendChild(header);

      if (laneDef.subtitle) {
        const sub = document.createElement("div");
        sub.className = "db-lane-sub";
        sub.textContent = laneDef.subtitle;
        laneEl.appendChild(sub);
      }

      const listEl = document.createElement("div");
      listEl.className = "db-list";
      if (items.length === 0) {
        const empty = document.createElement("span");
        empty.className = "db-empty";
        empty.textContent = laneDef.emptyText || "Drag columns here";
        listEl.appendChild(empty);
      } else {
        items.forEach((item, idx) => {
          listEl.appendChild(buildPill(laneDef, item, idx));
        });
      }
      laneEl.appendChild(listEl);
      wireLaneDrop(laneEl, laneDef);
      board.appendChild(laneEl);
    }
    root.appendChild(board);
  }

  render();
}
"""

_DRAG_BOARD_COMP = st.components.v2.component(
    "universal_merge_drag_board",
    html=_HTML,
    css=_CSS,
    js=_JS,
    isolate_styles=True,
)


def _sanitize_list_order(returned: Any, current_items: list[str]) -> list[str]:
    """Keep user order for still-present items, drop stale items, append new ones."""
    valid = set(current_items)
    if not isinstance(returned, (list, tuple)):
        return list(current_items)
    seen: set[str] = set()
    out: list[str] = []
    for item in returned:
        s = str(item)
        if s in valid and s not in seen:
            out.append(s)
            seen.add(s)
    for item in current_items:
        if item not in seen:
            out.append(item)
            seen.add(item)
    return out


def _sanitize_board_lanes(
    returned: Any,
    default_shared: list[str],
    default_per_file: list[str],
) -> tuple[list[str], list[str]]:
    """Keep user lane placement/order for still-present columns and append new ones."""
    universe = list(dict.fromkeys(default_shared + default_per_file))
    valid = set(universe)
    if not isinstance(returned, dict):
        return list(default_shared), list(default_per_file)

    raw_shared = returned.get("shared")
    raw_per_file = returned.get("per_file")
    if not isinstance(raw_shared, (list, tuple)) or not isinstance(raw_per_file, (list, tuple)):
        return list(default_shared), list(default_per_file)

    seen: set[str] = set()
    shared_out: list[str] = []
    per_file_out: list[str] = []

    for item in raw_shared:
        s = str(item)
        if s in valid and s not in seen:
            shared_out.append(s)
            seen.add(s)

    for item in raw_per_file:
        s = str(item)
        if s in valid and s not in seen:
            per_file_out.append(s)
            seen.add(s)

    default_per_file_set = set(default_per_file)
    for col in universe:
        if col not in seen:
            if col in default_per_file_set:
                per_file_out.append(col)
            else:
                shared_out.append(col)
            seen.add(col)

    return shared_out, per_file_out


def column_organizer_board(
    shared_cols: list[str],
    per_file_cols: list[str],
    agreement_pct: dict[str, float] | None = None,
    key: str = "col_organizer",
) -> tuple[list[str], list[str]]:
    """Render a 2-lane drag-and-drop board for shared vs. per-file columns."""
    badges: dict[str, str] = {}
    if agreement_pct:
        for col, pct in agreement_pct.items():
            badges[col] = f"{pct:.0f}%"

    data: dict[str, Any] = {
        "mode": "board",
        "label": "Shared columns — drag to move between lanes or reorder",
        "helpText": "Percent badge = value agreement across overlapping IDs",
        "badges": badges,
        "lanes": [
            {
                "id": "shared",
                "title": "Kept once (shared)",
                "subtitle": "Merged into one column (blanks filled automatically)",
                "accent": False,
                "transferTo": "per_file",
                "transferSymbol": "→",
                "transferTitle": "Move to Kept per file",
                "emptyText": "Drag columns here to merge into one",
                "items": list(shared_cols),
            },
            {
                "id": "per_file",
                "title": "Kept per file",
                "subtitle": "Separate column per file — drag to reorder",
                "accent": True,
                "transferTo": "shared",
                "transferSymbol": "←",
                "transferTitle": "Move to Kept once (shared)",
                "emptyText": "Drag columns here to keep separately per file",
                "items": list(per_file_cols),
            },
        ],
    }

    default_state = {
        "lanes": {
            "shared": list(shared_cols),
            "per_file": list(per_file_cols),
        }
    }

    result = _DRAG_BOARD_COMP(
        key=key,
        data=data,
        default=default_state,
        on_lanes_change=lambda: None,
    )
    return _sanitize_board_lanes(result.lanes, shared_cols, per_file_cols)


def sortable_pill_list(
    items: list[str],
    key: str,
    label: str = "",
    badge_first: str | None = None,
    help_text: str = "",
) -> list[str]:
    """Render a single-lane horizontal drag-and-drop sortable pill list."""
    data: dict[str, Any] = {
        "mode": "single",
        "label": label,
        "helpText": help_text,
        "badgeFirst": badge_first,
        "badges": {},
        "lanes": [
            {
                "id": "items",
                "accent": False,
                "items": list(items),
            }
        ],
    }
    result = _DRAG_BOARD_COMP(
        key=key,
        data=data,
        default={"lanes": list(items)},
        on_lanes_change=lambda: None,
    )
    return _sanitize_list_order(result.lanes, items)
