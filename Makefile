PYTHON ?= python

.PHONY: test setup

# made-up ROMs only
test:
	$(PYTHON) -m unittest discover -s snesdis/tests -t .

setup:
	$(PYTHON) -m snesdis setup
