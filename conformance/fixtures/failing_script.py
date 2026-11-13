import sys

print("stdout before crash")
sys.stderr.write("stderr before crash\n")
raise ValueError("portable failure message")

