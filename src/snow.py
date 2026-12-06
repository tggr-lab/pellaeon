"""Snow in the 3D view: 'make it snow'. One extra model of small white flakes that drift down the screen around
whatever is shown. It touches nothing else, is left out of saved sessions and of 'view' framing, and closing the model
(or snow(stop)) ends it. Play, on request only."""
from typing import Any, Dict

AMOUNTS = {"light": 250, "normal": 600, "heavy": 1500}
NAME = "snow"


def _flake_geometry():
    """A small sphere (80 triangles): round at any zoom, and cheap enough for 1500 copies."""
    from chimerax.surface import sphere_geometry2
    return sphere_geometry2(80)


def step(uvw, sway, dt: float, speed: float = 0.22):
    """One time step in the view box (u right, v up, w toward the back, each in [-1, 1]): flakes fall, sway a little,
    and one that leaves the bottom comes back at the top. Pure arithmetic, tested without ChimeraX."""
    import numpy as np
    sway = sway + dt * 1.7
    uvw = uvw.copy()
    uvw[:, 1] -= dt * speed * (0.6 + 0.8 * ((np.arange(len(uvw)) * 0.618) % 1.0))     # each flake its own pace
    uvw[:, 0] += dt * 0.05 * np.sin(sway)
    below = uvw[:, 1] < -1.0
    uvw[below, 1] += 2.0
    uvw[:, 0] = (uvw[:, 0] + 1.0) % 2.0 - 1.0
    return uvw, sway


def _make_model(session, count: int):
    import numpy as np
    from chimerax.core.models import Model

    class SnowModel(Model):
        SESSION_SAVE = False
        skip_bounds = True          # 'view' frames the structure, not the snow
        pickable = False

        def __init__(self, session, count):
            Model.__init__(self, NAME, session)
            rng = np.random.default_rng(1985)
            self._uvw = rng.uniform(-1.0, 1.0, (count, 3))
            self._sway = rng.uniform(0.0, 6.283, count)
            self._size = rng.uniform(0.6, 1.4, count)
            self._last = None
            self._box_at = None
            self._box_cache = None
            va, na, ta = _flake_geometry()
            self.set_geometry(va, na, ta)
            self.color = (255, 255, 255, 255)
            self._handler = session.triggers.add_handler("new frame", self._frame)
            self._place()

        def _box(self):
            """Centre and half-size of the box the flakes live in: around what is shown, in the camera's axes."""
            import time
            now = time.time()
            if self._box_at is None or now - self._box_at > 2.0:      # bounds of a large scene are not free: every 2 s
                b = self.session.main_view.drawing_bounds()
                self._box_cache = (np.zeros(3), 20.0) if b is None else (np.array(b.center(), float), max(8.0, 1.4 * float(b.radius())))
                self._box_at = now
            return self._box_cache

        def _place(self):
            from chimerax.geometry import Places
            centre, half = self._box()
            axes = np.array(self.session.main_view.camera.position.axes(), float)       # right, up, toward the viewer
            xyz = centre + half * (self._uvw @ axes)
            sas = np.empty((len(xyz), 4), np.float32)
            sas[:, :3] = xyz
            sas[:, 3] = (half * 0.006) * self._size
            self.positions = Places(shift_and_scale=sas)

        def _frame(self, *_):
            import time
            if self.deleted:
                from chimerax.core.triggerset import DEREGISTER
                return DEREGISTER
            now = time.time()
            dt = 0.04 if self._last is None else min(0.2, max(0.0, now - self._last))
            self._last = now
            if self.display:
                self._uvw, self._sway = step(self._uvw, self._sway, dt)
                self._place()

        def delete(self):
            h, self._handler = self._handler, None
            if h is not None:
                self.session.triggers.remove_handler(h)
            Model.delete(self)

    return SnowModel(session, count)


def _snow_models(session):
    return [m for m in session.models.list() if getattr(m, "name", "") == NAME and type(m).__name__ == "SnowModel"]


def snow(session, amount: str = "normal", stop: bool = False) -> Dict[str, Any]:
    """Start, change or stop the snow. Returns what happened, for the reply."""
    old = _snow_models(session)
    if stop:
        if not old:
            return {"snow": "off", "note": "It was not snowing."}
        session.models.close(old)
        return {"snow": "off", "note": "The snow model was closed; nothing else changed."}
    amount = amount if amount in AMOUNTS else "normal"
    if old:
        session.models.close(old)
    m = _make_model(session, AMOUNTS[amount])
    session.models.add([m])
    return {"snow": "on", "amount": amount, "flakes": AMOUNTS[amount], "model": "#" + m.id_string,
            "note": "Snow is one extra model (%s) drawn over the view; your structures are untouched. It shows in saved "
                    "images and movies, is not saved in sessions, and stops with snow(stop) or by closing that model."
                    % ("#" + m.id_string)}
