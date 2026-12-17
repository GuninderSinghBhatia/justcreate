from src.assemble import split_sites


def test_site_split():
    items = [dict(site=str(i), purpose=str(i%8), sub_style=str(i%6)) for i in range(89)]
    result = split_sites(items)
    assert result == split_sites(list(reversed(items)))
    assert {k:len(v) for k,v in result.items()} == dict(train=81,val=4,test=4)
    sites = [x['site'] for group in result.values() for x in group]
    assert len(set(sites))==len(sites)==89
    assert len({x['sub_style'] for x in result['test']})==4
