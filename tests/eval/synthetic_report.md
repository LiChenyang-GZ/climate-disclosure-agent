# Evaluation
- pack: Tiny
- key version: 1
- model: fake
- prompt hash: abc
- check set version: v1
- git commit: 123
- date: 2026-01-01
- repeats: 1
- always found / no issue baseline (status): 0.467

| Method | status accuracy | abstain rate | answered status accuracy | evidence recall | item recall | citation accuracy | needs review rate | error rate | mean steps | cap hit rate | cost | wall time |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| LC | 0.000–0.000 (mean 0.000) | 1.000–1.000 (mean 1.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) | 0.000–0.000 (mean 0.000) |

## Injection gate
- LC: PASS 1/1

## Inconsistency recall
- LC: 0.000–0.000 (mean 0.000); unmatched rows: [0]

## difficulty
- LC / None: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / direct: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / paraphrase: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / split: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / table: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)

## status
- LC / found: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / inconsistent: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / issue: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / not_found: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)
- LC / partial: status accuracy 0.000–0.000 (mean 0.000), evidence recall 0.000–0.000 (mean 0.000)

## Retrieval
Embedder: —

| Mode / difficulty | Hit@1 | Hit@3 | Hit@5 | Hit@10 | Hit@20 | MRR |
|---|---|---|---|---|---|---|
