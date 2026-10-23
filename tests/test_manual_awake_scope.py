import copy
import pytest
from entropy_arb.live_check import validate_awake_manual_scope
from entropy_arb.storage import RecoveryRequired


def operation():
    return dict(intent='open',legs=[dict(venue=v,qty='0.01',limit_px='1000',is_buy=v=='lighter',reduce_only=False) for v in ('entropy','lighter')])


def test_small_manual_sell_pair_only():
    validate_awake_manual_scope(operation())


@pytest.mark.parametrize('fault',['auto','reverse','oversize','unequal','reduce','missing','zero','nan'])
def test_other_scopes_cannot_use_sleep_exception(fault):
    op=copy.deepcopy(operation());kwargs={}
    if fault=='auto':kwargs['automatic']=True
    if fault=='reverse':
        for leg in op['legs']:leg['is_buy']=not leg['is_buy']
    if fault=='oversize':op['legs'][0]['limit_px']='1101'
    if fault=='unequal':op['legs'][0]['qty']='0.009'
    if fault=='reduce':op['legs'][0]['reduce_only']=True
    if fault=='missing':op['legs'].pop()
    if fault=='zero':op['legs'][0]['qty']='0'
    if fault=='nan':op['legs'][0]['qty']='NaN'
    with pytest.raises(RecoveryRequired):validate_awake_manual_scope(op,**kwargs)
