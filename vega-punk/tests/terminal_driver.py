"""Drive the production event handler and render via Ratatui's TestBackend."""

import asyncio
from contextlib import asynccontextmanager


class Driver:
    def __init__(self, app, size):
        self.app = app
        self.size = size

    @property
    def screen(self):
        return self.app.preview(*self.size)

    async def press(self, *keys):
        for key in keys:
            await self.app.handle(key)
            self.screen

    async def paste(self, text):
        await self.app.handle("paste", text)

    async def pause(self, delay=0):
        await asyncio.sleep(delay)
        await self.app.refresh()

    async def select(self, label):
        panel = self.app.panels[-1]
        labels = [panel.items[i][0] for i in panel.matches()]
        for _ in range((labels.index(label) - panel.selected) % len(labels)):
            await self.press("down")
        assert "› " + label in self.screen
        await self.press("enter")


@asynccontextmanager
async def terminal(app, size=(100, 30)):
    async with app.mounted():
        yield Driver(app, size)
