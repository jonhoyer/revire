import argparse
from sample_pkg import TAG
from . import math_utils

parser = argparse.ArgumentParser()
parser.add_argument("--value", type=int, default=6)
parser.add_argument("--mult", type=int, default=7)
args = parser.parse_args()

computed = math_utils.scale_value(args.value, args.mult)
print(f"{TAG}={computed}")
result = {"tag": TAG, "computed": computed}

