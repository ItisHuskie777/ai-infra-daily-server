from tests.models import delivery
from tests.models import item
from tests.models import ladders
from tests.models import lease
from tests.models import link
from tests.models import run_record
from tests.models import source
from tests.models.base import Model

ALL_MODELS: tuple[Model, ...] = (
    lease.MODEL,
    run_record.MODEL,
    delivery.MODEL,
    link.MODEL,
    item.MODEL,
    source.MODEL,
    ladders.STYLE,
    ladders.DEPTH,
    ladders.TOPIC_WEIGHT,
)
