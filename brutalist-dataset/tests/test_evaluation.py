from collections import Counter
from src.eval_generate import cases, messages, DATA
from src.eval_score import inspect, grams


def test_challenges():
    items=cases()
    assert len({c['id'] for c in items})==48
    assert sorted(Counter(c['style'] for c in items[:36]).values())==[6]*6
    assert len({c['site'] for c in items[36:]})==4


def test_blind_prompt():
    item=cases()[-1]
    for mode in ('base','fewshot','directed','tuned'):
        msgs=messages(item,mode)
        assert msgs[-1]['content']==item['brief']
        assert not any(item['site'] in x['content'] for x in msgs)
        assert len(msgs)==(6 if mode=='fewshot' else 2)
        assert all(x['content']!=(DATA/'tierB'/(item['site']+'.html')).read_text(encoding='utf8') for x in msgs)


def test_no_hidden_keyword_credit():
    item=cases()[0]
    result=inspect('<html><body><script>seed</script><div>swap',item)
    assert 'incomplete_document' in result['errors']
    assert 'tag_mismatch' in result['errors']
    assert 'seed' in result['missing'] and 'swap' not in result['missing']


def test_grams():
    assert grams('one two three four five six seven eight nine ten eleven twelve') == grams('ONE   two three four five six seven eight nine ten eleven twelve')
    assert not grams('hello')
