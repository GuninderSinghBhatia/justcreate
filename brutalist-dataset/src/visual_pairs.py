"""Flag similar desktop and mobile screenshots without removing training examples."""
import json
from src.common import DATA
import torch


def main():
    torch.set_num_threads(3)
    rows = [json.loads(line) for line in (DATA / 'similarity_all.jsonl').read_text().splitlines()]
    sites = [r['domain'] for r in rows if len(r.get('clip', {})) == 2]
    matrices = []
    for view in ('desktop_1440', 'mobile_390'):
        vectors = torch.stack([torch.load(DATA / 'clip_vit_b32' / f'{d}_{view}.png.pt',
                                          weights_only=True, map_location='cpu') for d in sites])
        matrices.append(torch.einsum('ivd,jvd->ij', vectors, vectors) / vectors.size(1))
    scores = torch.minimum(*matrices)
    pairs = torch.triu(scores >= 0.97, diagonal=1).nonzero().tolist()
    with (DATA / 'visual_pairs.jsonl').open('w', encoding='utf8') as f:
        for i, j in pairs:
            print(json.dumps(dict(sites=[sites[i],sites[j]], min_similarity=float(scores[i,j]))), file=f)
    print(len(sites), 'pages compared,', len(pairs), 'pairs flagged')


if __name__ == '__main__':
    main()
