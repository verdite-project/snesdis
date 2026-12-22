"""Tests with made-up ROMs. In the toolkit's own repository there is no game: a made-up profile stands in."""
import os

from snesdis import profile

try:
    profile.find()
except profile.ProfileError:
    os.environ["GAME_PROFILE"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "game.toml")
