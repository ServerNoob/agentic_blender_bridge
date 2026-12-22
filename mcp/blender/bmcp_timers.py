"""Blender never runs bpy.app.timers without a window. This stands in for them, with the same rules."""

import time
import traceback

import bpy


class Timers:
    def __init__(self):
        self.jobs = {}

    def install(self):
        from bpy.app.handlers import persistent

        for name in ("register", "unregister", "is_registered"):
            setattr(bpy.app.timers, name, getattr(self, name))

        @persistent
        def on_load(*_):
            self.jobs = {f: j for f, j in self.jobs.items() if j[1]}

        bpy.app.handlers.load_pre.append(on_load)

    def register(self, function, *, first_interval=0, persistent=False):
        self.jobs[function] = [time.monotonic() + first_interval, persistent]

    def unregister(self, function):
        if self.jobs.pop(function, None) is None:
            raise ValueError("Error: function is not registered")

    def is_registered(self, function):
        return function in self.jobs

    def run(self):
        for function, job in list(self.jobs.items()):
            if self.jobs.get(function) is not job or job[0] > time.monotonic():
                continue
            try:
                again = function()
            except Exception:
                traceback.print_exc()
                again = None
            if self.jobs.get(function) is job:
                if again is None:
                    del self.jobs[function]
                else:
                    job[0] = time.monotonic() + again
