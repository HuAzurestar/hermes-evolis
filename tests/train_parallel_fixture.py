"""Native Pack harness with two independent ordered pairs, not the seven-car scenario."""

import test_train_pack_intake as intake
import train_seven_car_fixture as scenario

from evolis.storage.train_dispatch import DispatchIndex

__all__ = ['TwoPairs']


class TwoPairs(scenario.SevenPack):
    source_numbers = (1, 2, 3, 4)
    new_base: str
    fixture = intake.PackFixture.fixture

    def prepare(self, *, conflict=False):
        self.index = DispatchIndex(self.fleet.storage.database)
        self.fleet.configure(self.fleet.read().revision, 2)
        self.expect_batches('AB', 'CD')
        self.request = self.preview()
        return super(scenario.SevenPack, self).prepare(conflict=conflict)
