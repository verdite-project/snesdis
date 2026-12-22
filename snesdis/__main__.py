"""python -m snesdis COMMAND ..., or python path/to/snesdis COMMAND ..."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if sys.path and os.path.abspath(sys.path[0] or ".") == HERE:
    sys.path[0] = os.path.dirname(HERE)         # run as a directory: the package's modules are not top level ones

if __name__ == "__main__":
    from snesdis import cli
    sys.exit(cli.main(sys.argv[1:]))
