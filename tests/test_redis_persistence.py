"""The Redis persistence check at `gleitzeit serve` start."""

from gleitzeit.core import redis_persistence as rp


class FakeRedis:
    def __init__(self, appendonly="no", save="", fail=False):
        self.values, self.fail = {"appendonly": appendonly, "save": save}, fail

    def config_get(self, name):
        if self.fail:
            raise PermissionError("CONFIG disabled")
        return {name.encode(): self.values[name].encode()}      # redis-py without decode_responses


def test_append_only_is_ok():
    assert rp.describe(FakeRedis(appendonly="yes"))[0] == rp.OK


def test_snapshots_only_is_a_note_with_the_risk():
    level, message = rp.describe(FakeRedis(save="3600 1 300 100"))
    assert level == rp.NOTE and "appendonly yes" in message and "3600 1 300 100" in message


def test_no_persistence_warns():
    level, message = rp.describe(FakeRedis())
    assert level == rp.WARN and "loses all" in message


def test_disabled_config_command_is_reported_not_fatal():
    assert rp.describe(FakeRedis(fail=True))[0] == rp.UNKNOWN


def test_the_real_redis_answers():
    import redis
    from conftest import REDIS_URL
    level, _ = rp.describe(redis.Redis.from_url(REDIS_URL))
    assert level in (rp.OK, rp.NOTE, rp.WARN, rp.UNKNOWN)
