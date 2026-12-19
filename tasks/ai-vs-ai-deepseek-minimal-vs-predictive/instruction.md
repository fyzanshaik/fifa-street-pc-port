# Play Home against the local predictive controller

Use deepseek-v4.1-flash to finish ahead in offline five-a-side.
Play for 180 seconds using fresh pitch observations and Pad 0.
Use minimal fallback while waiting for the model.
The harness handles setup, the opponent and controller release.

The last active score determines the outcome. A Home win earns 1, a draw
0.5 and a loss 0. Invalid trials earn zero.
