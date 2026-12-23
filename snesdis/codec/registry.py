"""The codecs of the game, as the generic tools see them.

A codec turns ROM ranges into editable files under assets/<codec>/ and back; db/assets/<codec>.txt
lists its ranges and its build command. The profile names a module ([plugins] codecs) with

    CODECS = an instance of a subclass of Codecs

Without one, a game has no codecs: every data range comes from the database or from the ROM.
"""
from snesdis.cli import command
from snesdis import profile as gameprofile


class Codecs:
    names = ()              # the codecs: each has a directory in the asset tree
    sources = ()            # files and directories (relative to the game root) whose content can change
    #                         what a codec extracts: the codecs, and any code they share
    whole = ()              # codecs whose ranges are one object each: the start of a changed range
    #                         stays its start, whatever its first bytes are
    labels_command = ""     # what rewrites db/assets/labels/*/labels.txt

    def extract_command(self, codec):
        """Command line that extracts `codec` into the asset tree (run in the game root)."""
        raise NotImplementedError

    def padding(self, codec):
        """Byte that may follow a built file shorter than its range in a modified build, or None."""
        return None

    def renames(self):
        """{codec: {old text label: new text label}} for edited files without an extraction record."""
        return {}

    def pointer_fields(self, rom):
        """[(ROM address, target address, evidence)]: 16-bit words inside codec ranges that the codec
        writes from labels, so they must follow the link. A fourth item names another form, written as in a
        `ptrfield` line: "ptr24", "ptr24 lin=86" for a packed pointer, "ptr24 base=D9 flags=$800000" (snesdis.model.packed: value() gives
        what the codec has to write, or None for an address the form cannot name)."""
        return []

    def edited_fields(self, codec, address, data, tree):
        """Where the pointers of an edited range are, for a --mod build: the range of `codec` that starts at the ROM
        address `address` has become `data`, built from the asset tree `tree`. Without this hook the build compares the
        old bytes with the new ones, which cannot tell what became of a pointer between two edits.

        -> None for a range the codec says nothing about, else the list of all its pointers, also those an edit left
        alone: [(offset in data, target)] or [(offset, target, form)], form as in pointer_fields ("ptr16" without one).
        A target is
            an address              a place of the original ROM; it follows the link, also into an edited range
            (start, offset)         `offset` bytes behind the start of the codec range at the ROM address `start`, in
                                    the new bytes of that range (which may be this one)
        The bytes in data must hold the pointer as if every range still began where it did in the original:
        target, or start + offset."""
        return None

    def label_files(self, database):
        """({codec: text of db/assets/labels/<codec>/labels.txt}, [messages about labels left out])."""
        return {}, []

    def text_labels(self, codec, rom, tree=None):
        """{text label: address} of the codec's texts, from the ROM or from the asset tree `tree`."""
        return {}


def current():
    mod = gameprofile.current().plugin("codecs")
    return Codecs() if mod is None else mod.CODECS
