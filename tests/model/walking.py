"""Runs one walk through a driver and checks every step against the model."""

from tests.instrumentation.recorder import RECORDER
from tests.model.drivers import Driver
from tests.models.walks import Walk


async def follow(driver: Driver, walk: Walk) -> None:
    model = driver.model
    RECORDER.start(model.name)
    assert await driver.state() == model.initial

    for step in walk.transitions:
        stays = step.source == step.target
        before = await driver.unchanged(step.event) if stays else None
        output = await driver.apply(step.event)
        reached = await driver.state()

        assert reached == step.target, f"{step.label}: the service is in {reached!r}"

        if step.output is not None:
            assert output == step.output, f"{step.label}: the service said {output!r}"

        if before is not None:
            assert await driver.unchanged(step.event) == before, (
                f"{step.label}: the step changed stored state"
            )

        RECORDER.record(model.name, step)
