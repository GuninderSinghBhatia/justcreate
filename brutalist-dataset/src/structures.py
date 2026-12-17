"""Find matching HTML structures locally. Do not drop a site on structure alone."""
from collections import defaultdict
from hashlib import sha256
from html.parser import HTMLParser
import json
from src.common import DATA
from src.sol_batch import EXCLUDED


class Structure(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = []

    def handle_starttag(self, tag, attrs):
        self.tags.append('<' + tag + '>')

    def handle_endtag(self, tag):
        self.tags.append('</' + tag + '>')


def main():
    groups = defaultdict(list)
    for path in sorted((DATA / 'tierB').glob('*.html')):
        if path.stem in EXCLUDED:
            continue
        tree = Structure()
        tree.feed(path.read_text(encoding='utf8'))
        tree.close()
        key = sha256(''.join(tree.tags).encode()).hexdigest()
        groups[key].append(path.stem)
    with (DATA / 'structure_groups.jsonl').open('w', encoding='utf8') as f:
        for key, sites in groups.items():
            print(json.dumps(dict(structure=key, domains=sites)), file=f)
    print(sum(map(len,groups.values())), 'pages', len(groups), 'structures',
          sum(len(g)>1 for g in groups.values()), 'groups to compare')


if __name__ == '__main__':
    main()
