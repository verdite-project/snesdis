# The database (`db/`)

Everything known about the game is text in `db/`; the source is generated from it and the ROM. Edit `db/`,
never the generated source. All files are lines of `<address> ...`; `#` starts a comment.

- [Files](#files)
- [Addresses](#addresses)
- [Module map](#module-map)
- [Tracing](#tracing)
- [Service calls](#service-calls)
- [Labels and comments](#labels-and-comments)
- [RAM, records, constants](#ram-records-constants)
- [Register context](#register-context)
- [Operands and stack frames](#operands-and-stack-frames)
- [Data](#data)
- [Addresses in code and data](#addresses-in-code-and-data)
- [Asset manifests](#asset-manifests)
- [Build](#build)
- [Generated source](#generated-source)

## Files

```
db/
  modules.txt                 which source file and module every byte of the ROM belongs to
  layout.txt                  the cut into files, when relayout.py makes modules.txt (optional)
  seeds.txt                   where the trace starts; hooks, table lengths, pointer rules
  cpu.txt                     SA-1 cartridges: which processor runs a range, where the way there does not tell it (optional)
  services.txt                services called with COP or BRK: names and typed parameters (optional)
  global/ram.txt, structs.txt, consts.txt     what several modules share
  modules/<module>/
    labels.txt comments.txt ram.txt structs.txt consts.txt
    context.txt operands.txt frames.txt data.txt trace.txt        written by hand
    code.txt seeds.auto.txt                                       written by trace.py, discover.py
    context.auto.txt operands.auto.txt data.auto.txt              written by reloc.py
  assets/<codec>.txt          ranges a codec rebuilds
  audit_ok.txt                findings of audit.py that need nothing, with the reason
  unread_fill.txt             fill runs a padded ROM may use (unreadfill.py)
  unreferenced.txt            labels known to be unreferenced (unrefcheck.py)
```

Never edit a generated file; a line written by hand wins over a generated one. Any file may be missing.

## Addresses

- ROM addresses are canonical ([profile.md](profile.md#addresses)): `C0:1234`, `C01234` or `$C01234`, even when the code runs in a
  mirror bank. Exception: seed files use the address at which the code **runs** (`00:8004`).
- RAM is `7E:xxxx`, `7F:xxxx`; `00:1D01` is the same byte as `7E:1D01`. The I-RAM of an SA-1 cartridge is `00:3000-37FF`, its BW-RAM `40:0000` and up.
- Ranges are `start-end`, end **exclusive**, or `start +length`. With 32 KB banks the end of a bank is the start of the next.
- Numbers: `$1F`, `0x1F`, `%00011111`, decimal.

## Module map

`db/modules.txt`:

```
# <range>          <module>  <source file>       [run=BB] [image=NAME] [fixed]
C0:8000-C1:0000    system    system/bank_C0.s    run=00
C1:0000-C2:0000    unsorted  unsorted/bank_C1.s
```

- Every ROM byte belongs to one line; a line is one source file and may not cross a bank.
- `run=BB`: the code runs in this other bank (a mirror). Under HiROM the upper half of a bank whose code is also reached from bank `00` (reset, interrupts) keeps
  `run=80` or `run=00`: a file without it may be moved to the lower half, which bank `00` does not show. The check of moved ROMs refuses that. `trace.py --set-run` writes it for a new game.
  Data has the same trouble, and no check of the moved ROM reports it: the address stays right as a number, but bank `$86` shows nothing below `$8000`. So `lint` warns when addresses in the banks
  `$00`-`$3F` and `$80`-`$BF` reach data of a file without `run=`: cut the file at `xx:8000` and give the upper part the bank the game uses.
- `fixed`: the file keeps its address (header and vectors; data addressed by bank and computed offset).
- An SA-1 cartridge needs no `run=`: code runs in `$C0-$FF`. Its bank `00` shows C0:0000-7FFF, but at `8000-FFFF`, which `run=` cannot say. The few instructions
  that run there (the start-up code behind the vectors) stay in the file of bank `C0`; `trace.py` warns only when one of them jumps with 16 bits.
- `image=NAME`: not ROM, but a program that runs from RAM; needs an `overlay` seed and a packing plug-in.
- `extra <module> <file under db/>`: further database files of a module.

`python tools/dis/relayout.py` cuts the source anew from `db/layout.txt` (`<start> <module> <file> [options]`): it moves every line of
the database to its new module, and refuses a cut through a routine.

## Tracing

`trace.py` is a pure function of the ROM and the seeds. It follows the control flow, keeps the M and X flags through `REP`, `SEP`,
`PHP`, `PLP` and calls, reads jump tables, and writes `code.txt`: ranges with widths and a tier.

| Tier | Meaning |
|---|---|
| `t1` | reached from a vector or from a seed with a proof |
| `t2` | probably code: follows code and decodes cleanly, or a seed without a proof |
| `t3` | probably code: found in a gap by its statistics (`discover.py`) |

The best way counts: all that is reached from the `t1` seeds, also by addresses that the program stores, is traced first. So code with `t2` is reached only from code that has no better proof.

### Seeds

In `db/seeds.txt`, or `trace.txt` of a module. Write the proof in a comment on the line.

| Line | Use |
|---|---|
| `seed 00:8004 m8 x8 t1 [entry] [cpu=sa1]` | start of code with these widths; `entry`: not a routine start; `cpu=sa1`: the second processor of an SA-1 cartridge starts here ([more](#addresses-in-code-and-data)). `hook`, `immarg` and `immslot` take it too |
| `notcode <range>` | never decode; also the way to refuse a find of `discover.py` |
| `tablelen <address of the jump> <n>` | number of entries of the table that `jmp (t,x)` / `jsr (t,x)` reads; a `$0000` or `$FFFF` inside is an empty entry. `jmp ($0000,x)` with the address of the entry in X has no table of its own: `0`, and `codetable … site=<the jump>` for each table; the operand stays a number. For every other table of code addresses use `codetable` |
| `cop <n> <bytes> [code16=..] [code24=..] [ptr16=..] [ptr24=..] [list=<mask>] [table=<kind>] [when8[@N]=<value>] [end] [partial]` | `COP #n` is a service of the game with that many bytes of parameters behind it, often 0 (below; better: [services.txt](#service-calls), which names it too). `brk` for `BRK #n`; `any` for every number without a line of its own |
| `anybank <range>` | this code runs in more than one bank that shows it; no warning about it. Code that bank `00` of an SA-1 cartridge shows at another address needs no such line |
| `hook $0125 [ptr16] m8 x16` | code addresses stored in this RAM cell are entry points. The bank is the one stored in the third byte, or in the upper half of a 16-bit store to the second; else that of the code that stores. `ptr16`: the cell is only a word (`jmp ($0125)`), and what is stored behind it is something else. `minus1` at the end: the cell holds the address minus 1, for an `RTS` or `RTL` |
| `immarg <routine> X m16 x16 [bank=A] [slot=$off] [minus1] [entry] [D=<value>] [DB=<bank>]` | a constant in this register at a call of the routine, or at a jump to it, is a code address. `minus1`: the address minus 1. `entry`: a place inside a routine. `D`, `DB`: what the registers hold there, as with `entry` lines. With `slot`, the address is a target of every `ijump` line with that slot. So one line settles the calls that give up the processor, `ldx #next-1 : jmp yield`: `immarg <yield> X m16 x16 slot=$0408 minus1 entry D=$0400 DB=$7E` |
| `immslot <range> <operand> m16 x16` | in the range, constants stored to this operand (`sta $008E,x`, `sta $7F1000,x`, or `sta $30` for `$0030`) are code addresses; `minus1` as above |
| `codetable <range> m16 x16 [bank=BB\|ptr24] [stride=N] [minus1] [entry] [site=<jump>[,<jump>...]]` | every word of the range is the address of code (with `minus1`: the address minus 1, as `RTS` takes it), reached by the jump at `site`, or by each of several jumps that use the same table. It makes the seeds and the pointer fields at once. `ptr24`: entries of three bytes with the bank; `stride=N`: an entry every N bytes and other data between them (the range ends with an entry or with the bytes behind it); `entry`: the targets are places inside a routine and do not become routines |
| `inlinetable <routine> m8 x16 [site=<jump>]` | every call of this routine is followed by a table of words, code addresses in the bank of the call. The routine takes its return address as the base of the table, jumps to one entry with these widths, and never comes back: the entry returns for the caller. Each table ends where the first code behind it begins; `tablelen <the call> <n>` gives another length. `site`: the jump inside that does it, which then counts as settled |
| `ijump <address> [slot=$off] <targets...>` | targets of a jump through RAM, or of a `jmp` or `jml` to a place in RAM where the program has built the jump that goes on; with `slot`, also what `immslot` and `immarg` lines find for that slot. `dispatch.py` then counts the jump as settled. When a routine that is called ends in the jump, its targets return for it, and the code behind the call is followed |
| `preserve <routine>` | returns with the caller's widths |
| `returns <routine> m16 x16` | returns with these widths, whatever the paths inside seem to say, also when they show no return. `dispatch.py` lists the calls behind which the trace did not go on |
| `skipcall <address>` | do not follow this call target |
| `setmx <address> m8 [x16]` | widths of this instruction, whatever path reaches it; also when the trace tries whether an address leads to code |
| `nobranch <address>` | do not follow the taken side |
| `noexit <address>` | this `RTS`/`RTL` is a jump, not a return |
| `overlay <ram> <packing> <rom> [<rom>...]` | a packed program that runs from RAM, or a packed block of data that holds addresses (then `<ram>` may be any address that is no ROM). Types in `data.txt`, `ptrfield` lines and the pointer fields of a codec take its unpacked addresses. A range of `db/assets/` cannot lie in it: an edit comes in through `pack` of the packing. The build assembles and packs it only when a line in `db/assets/` names the place of the packed bytes, `C7:7C00 C7:B464 {build}/assets/programs/boot.bin`, which needs no `cmd`; without it the source has the bytes of the ROM, and the check of a moved ROM fails. More ROM addresses name further copies of the same packed bytes; each needs such a line of its own |

**`COP` as a service call.** Some games call their system with `COP #n` and put the parameters behind it. Without a `cop` line for the
number the trace ends there. The lists say at which offsets behind the two bytes of the `COP` an address is: `code16`, `code24` are
followed, `ptr16`, `ptr24` are data; a 16-bit one is in the bank of the program. `end`: the program does not go on behind the parameters. `list=$7000`: a list
of words comes first, up to and with the first word that has no bit of the mask; the other offsets count from behind it.

The parameters may depend on the first of them. A number can have several lines when each has another condition: `when8=V`, only where the first parameter byte is `V`; `when16=V`, only where the
first word is; `when8@2=V` looks at the byte at offset 2 instead. The line without a condition is for all other values. `table=code16` (or `code24`, `ptr16`, `ptr24`): the first two bytes are the first and the last number of a table of addresses that
follows the `<bytes>` parameters, one for each number. Conditions and table count from behind a `list=`. If no line of a number fits, the trace stops there and says so; `any` does not step in.

```
cop $30 9                     # nine bytes ...
cop $30 6 when16=0            # ... but six when the first word is 0
cop $31 1
cop $31 4 when8=$FF code24=1  # $FF and a far address
cop $32 2 table=code16        # first, last, then last - first + 1 code addresses in the bank of the program
```

Read the handler to get these facts. The trace writes a
`copargs` line in `code.txt` for each such `COP`; the parameters move with it, and its addresses are relocated.

What the trace could not follow without being wrong anywhere is listed as `not followed`, with the place that did not decode.
A guessed address must not join traced code in a state that code never runs in, unless the code there begins with the `REP` or `SEP` that sets it.
An entry there is mostly the best hint at a missing line.

```
python tools/dis/trace.py --check      # would the map change? writes nothing
python tools/dis/trace.py              # write it; stops at CODE LOST (more than [trace] max_drop percent)
python tools/dis/dispatch.py           # jumps whose targets are not known, with a line to paste for each; untraced bytes that look like code
python tools/dis/discover.py           # propose code in the gaps
```

`discover.py` proposes nothing in a declared `codetable`, nor at bytes that traced code loads by a long address.

Exit status 1 on damage: a bad opcode, overlapping instructions, an operand-width conflict, a call into the I/O area, code that runs
into `notcode`.

## Service calls

`services.txt` declares what `COP #n` and `BRK #n` do in this game: one line for each number, with a name and the parameters in order.
The trace takes lengths and code addresses from it, and the source shows each call as one line, a macro of the generated `include/services.inc`:

```
cop $08 SRV_IF_FLAG    flag:word,hex3,bits=FlagState,of=StoryFlag target:code16
cop $1C SRV_SHOW_FAR   bank:byte text:ptr16,bankat=bank
cop $C1 SRV_WAIT       frames:word,dec
```
```
    SRV_IF_FLAG SET | FLAG_DOOR_OPEN, @open       ; .byte $02, $08 / .word $8012 / .addr .loword(@open)
    SRV_SHOW_FAR GateText+26                      ; .byte $02, $1C, ^(GateText+26) / .addr .loword(GateText+26)
    SRV_WAIT 60
```

`cop|brk <number> <NAME> [when8[@N]=V | when16[@N]=V] [end] [<parameter>:<type>[,<option>...] ...]`. Conditions and `end` as for the `cop` lines
[above](#seeds); several lines for one number have the same name and different conditions.

| Type | |
|---|---|
| `byte`, `word`, `long` | a number of 1, 2, 3 bytes |
| `sbyte`, `sword` | the same with a sign, in decimal |
| `code16`, `code24` | address of code, which the trace follows |
| `ptr16`, `ptr24` | address of data |

| Option | |
|---|---|
| `dec`, `bin`, `hex`, `hex1`-`hex6` | how a number is written; without it in hexadecimal with all digits, and with a sign in decimal |
| `of=GROUP` | the value is a constant of this group (`consts.txt`); one without a name stays a number |
| `bits=GROUP[/MASK]` | these bits are constants of the group, joined with `\|`. MASK: all bits of its constants when left out. What is left goes to `of=`. The order of the options is the order in the source. A constant with the value 0 is written when none of the bits is set |
| `bank=BB` | a 16-bit address in this bank, not in that of the program. With `bank=7E` it is RAM and gets the name from `ram.txt` |
| `bankat=<parameter>` | its bank is in this parameter of one byte. Both together are one argument |
| `lin=BB` | `ptr24` that counts 32 KB banks, as for [`ptrfield`](#addresses-in-code-and-data) |
| `none=V[-V]` | values that are no address (0, `$FFFF`, a range); may stand several times |
| `list=MASK` | first parameter only, a word: as many of them as there are, up to and with the first that has no bit of the mask |
| `table` | last parameter only, an address: one for each number from the first to the second parameter, which are bytes |
| `page=$21` | the byte is the low half of a hardware register: `<BG1HOFS` |

A `cop` line for the same number in `seeds.txt` is not needed. If there is one it must say the same, or be `partial`: the trace then goes by the `cop` line, and other lines
(`codetable`, `ptrfield`, `seed`) tell it the rest. That is for calls whose length a condition cannot describe.

- **Every address moves.** A parameter of an address type is relocated like any pointer. An address that stays a number, because it names no ROM or `none=` is missing, is a warning of lint.
- **What is not one line.** When a label that something refers to, code, or the end of the file lies inside the parameters, or a pointer where none is declared, the call is
  written as rows of numbers and addresses, and lint names it. Parameters never become an `.incbin`. A name for a parameter that nothing refers to is left out, with a warning.
- **One call with other operands**: a line in `operands.txt` with the address of the call, either all arguments with commas between them or `<parameter>=<expression>` for some:
  `C1:8000 frames=5*60`. It must give the bytes in the ROM.
- A group without any constant is only a number, but `show.py` can still search for it.

```
python tools/show.py SRV_WAIT                  # also cop:C1: parameters and every call
python tools/show.py FLAG_DOOR_OPEN            # who tests, sets or names it
python tools/show.py 'StoryFlag=$012'          # the same without a name
```

## Labels and comments

`labels.txt`: `<address> <kind> [name]`

| Kind | Is | Automatic name | Style |
|---|---|---|---|
| `routine` | start of a routine | `sub_C0012C` | `Subsystem_VerbNoun` |
| `entry` | second entry point, target from another routine | `loc_C00165` | the same |
| `local` | target inside one routine, `@name` | `@loc_C0015F` | lower case, written without `@` |
| `data`, `table` | start of data, of a pointer table | `data_C30748` | `PascalCase` |

Labels are made for every target without a line; a line gives a name, another kind, or a label that nothing refers to.
Global names are unique in the whole database. Do not write automatic names into the file. Lint warns about an address in a name
(`Table_C012`); a word such as `Screen_Fade` or `Math_Add8` is none.

`unreferenced.txt`: labels that nothing refers to although all is well (dead code, tables nobody reads); lint warns about every other one.
`unrefcheck.py --write-allow` writes the whole list; `--prune` only takes out the lines whose label has a reference now or is gone, and leaves the rest, comments too.

`comments.txt`: `<address> head|pre|eol <text>`. `head`: the block above the label; `pre`: a line above the
instruction; `eol`: at its end. The address must be the start of an instruction or of a data line.

## RAM, records, constants

`ram.txt`: `<address> <size> <name> [scope=A,B | in=WHERE,...] [of=Struct] [part] [note=text]`

- `scope=NAME`: visible only in code whose context has that scope. `in=ROUTINE` or `in=<range>`: only there; for scratch cells.
- `of=Struct`: an array of records; operands inside become `actors+$200+Actor::hp`.
- `part`: the name lies inside a larger one of the same scope on purpose. The innermost name wins, and the bytes between such names stay
  `larger+n`. Without the word lint warns: a buffer that was named too long hides the cells behind it.
- Save RAM is named the same way at its first bank.
- An operand gets the name when its address is known: a long one always; an absolute one with `DB=`
  (low RAM and hardware registers also without); a direct-page one with `D=`. RAM without a line gets `ram_7E1234`.

`structs.txt`:

```
struct Actor size=$200
  $00 2 xPos
  $110 2 targetX
  $114 2 arcState      view=swingArc
  $114 1 missileState  view=missile
end
```

`view=` names bytes with another meaning in other code; `of=Struct` on a field: records inside; `include=Struct` on the first line: the
other record's fields where this one has none. Names `a`, `x`, `y`, `s` are reserved by the assembler.

`consts.txt`: `<NAME> <value> [group]`. Used where an operand line or a parameter of a [service](#service-calls) names it or its group.

## Register context

`context.txt`: `<range> [D=..] [DB=..] [WIN=..] [X=..] [Y=..] [scope=..]`; the narrowest range wins.

| Field | Value | Effect |
|---|---|---|
| `DB=` | `$7E` | absolute operands are in this bank |
| `D=` | `$0200`, or a struct | direct-page operand is RAM at `D+n`, or a field |
| `X=`, `Y=` | a struct, `A\|B`, `Struct:view` | `operand,x` is a field of the record, `$7E0045,x` too (`$7E0000+Struct::field`), and on an SA-1 cartridge `$400045,x`; a place in it without a field stays a number |
| | `ptr` | the register is an address: the operand stays a number |
| | `offset` | the register is an offset: the operand names the table |
| `scope=` | `a,b` or `+a` | which scoped RAM names are visible; `+` in front of the outer ones |
| any | `?` | unknown again |

`reloc.py` finds most of `D` and `DB` itself (`context.auto.txt`), also from two halves (`lda #$43 : xba : lda #$00 : tcd`), and `D=frame-$0D` for code on a stack frame.
`per next-1 : jmp (cell)`, or the same with `PEA`, is a call when a `codetable` or `ijump` line gives its targets: what follows is part of the same routine and keeps its registers. Write only what the code
or a trace proves. A line inside a routine may give one of the two: the other stays what the code before it says. Where nothing leads to
the line, or an `entry` line names the place, a register it does not give is unknown.

## Operands and stack frames

`operands.txt`: `<address of the instruction> <expression>` gives the operand's value a meaning: `STATE_ACTIVE`, `.loword(Table)`, `^Table`,
`Actor::hp`, `sub_C25775-1`, `JOY_START | JOY_SELECT`. No `#`, `a:` or `,x`. It is used only if it gives exactly the bytes in the ROM;
otherwise lint and the build report it. The same holds for the lines of `operands.auto.txt`: one that does not fit, or a `ptrimm` line without effect, is an error when the address stays a
number, because such a ROM is right in its place and wrong when it moves. A code label of kind `local` that a line in another routine names becomes a global one (`loc_C12345`), with a warning: give it kind `entry` and a name. A plain number pins the operand: `C1:8000 $FF8000` for a store into the ROM that has no effect, `C1:8010 $E080` for a constant that looks like an address.

`Label+2` is the byte two behind the label in the original: in a `--mod` build it follows that byte, and the build refuses it when the byte lies in the edited part. A column of
records is another thing, `2+Label`: always two bytes behind the label, whatever became of the range.

For a call of a service see [above](#service-calls).

`frames.txt`: `<routine or range>[,...] <offset> <size> <name>` names locals of code with `D=frame`. `show.py --frame <routine>` prints the frame.

## Data

`data.txt`: `<range> <type> [key=value]`

| Type | Generated as | Options |
|---|---|---|
| `ptr16` | `.addr .loword(Label)` | `bank=BB` (else the bank of the program; bank `00` for the vectors of an SA-1 cartridge), `to=code` |
| `ptr24` | `.faraddr Label` | `to=code` |
| `bytes`, `words`, `longs` | rows | `cols=N` |
| `struct` | a row per record | `of=Struct` |
| `fill` | `.res` | |
| `text`, `asset` | `.incbin` | `path=` |

Untyped data is an `.incbin` of a slice cut from the ROM at build time. Values are written out only for small tables next to code (at most 256
bytes per line of `data.txt`); larger ones stay `.incbin`, so that no content gets into the repository. Pointer tables are always
written out.

## Addresses in code and data

For a source that can move, each address must be a label. `python tools/dis/reloc.py` derives what the data flow proves, with the rule after `#`:

- pointer constants (`operands.auto.txt`): pushed return addresses, the halves of a handler address stored in a hook, low word and bank stored in a cell used as `[cell]`,
  `MVN` sources, an index into a table at the start of a bank, `JML` built in RAM;
- pointer tables inside data (`data.auto.txt`): words the code loads and uses as addresses; none at an entry of a `codetable` or of a `ptrfield` with `stride`, whose line gives the true length and distance;
- pointers the codecs report.

With `--romread FILE` (from `coverage.py merge`) it also uses what the emulator saw being read. For the rest, in `db/seeds.txt`:

| Line | Use |
|---|---|
| `ptrarg <routine> X\|Y\|A\|$cell bank=A.lo\|A.hi\|BB\|DB\|$addr` | the routine takes a ROM address there; `DB`: in the data bank of the caller. A cell of the direct page can be written `$66`; the constant may also be the base in `adc #base / sta $66`. In X or Y it may come through A: `adc #base / tay`, with nothing between that sets A. Of two ways that branch to one call each gets its own bank |
| `ptrimm <address> bank=BB\|@<address> [minus1]` | this 16-bit constant or operand is an address in that bank (`minus1`: a return address, one less). `bank=@C2:8010`: the bank is the constant of the instruction at C2:8010 (`adc #low / sta $66 ... lda #bank / sta $68`), and both halves become expressions of the same label |
| `filler <range>` | unused space, also when it is not one run of one byte: stripes of `$00` and `$FF`, memory that was never written, what is left of another version of the code. Moved builds and longer edits take their room from it, so be sure that nothing reads it. When it ends its file and is not one run, all of its bytes are left out once the room is needed; in the middle of a file as many of the last ones as are needed, but one stays. The plain build keeps them |
| `ptrfield <address> ptr16\|ptr24 [end] [bank=BB\|bankat=+N] [stride=N count=K]` | pointers in data. `bankat`: the bank is the byte `N` behind the address in the same entry; where that is no ROM address the entry stays a number, and `reloc.py` counts those. On bytes that `data.txt` types as numbers or text it would have no effect, and `lint` and the build report an error: split that range around the pointer. In a `codetable`, where `$0000` is an empty entry, such a line makes it the address of the start of the bank: for a game that jumps there and has a routine there |
| `ptrfield <address> ptr24 lin=BB [stride=N count=K]` | packed pointers: 24-bit values that count banks of 32 KB from bank `BB` (below) |
| `ptrfield <address> ptr24 [base=BB [org=$8000]\|lin=BB] [flags=$800000] [stride=N count=K]` | `base`: the third byte is the bank minus `BB`; with `org`, the low word counts from there too. `flags`: these bits of the value are no part of the address (below) |
| `ptrfield <address> ptr16\|ptr24 end ...` | `end`, with every form: the pointer is the end of what stands in front of the address, not the start of what is there. In a table of lists, the word behind the last list. Written as `Label+length`; in a moved ROM it stays at that end when a gap follows, and a range that grows in a `--mod` build takes it along. The tool cannot decide this: a pointer to the end of its own table is as often the first one behind the table. In a codec range the codec says it ([`pointer_fields`](profile.md)) |
| `notptr <range>` | `reloc.py` finds tables by the code that reads them, and takes as many words as look like addresses. Nothing in this range is one: for numbers behind a table, also inside a range that a codec rebuilds. A `ptrfield` line or a codec that reports a pointer there is an error |
| `entry <address> [D=..] [DB=..] [WIN=..]` | what an entry point may rely on |
| `unit <range>` (also `<start> +<length>`) | reached by computed offsets: moves only as one piece. In a `--mod` build only the last thing in it may change its size |
| `align <range> <n>` | keeps its address modulo n: something reads the low bits |
| `wramptr <ram> ptr16\|ptr24\|ptrlo bank=BB`, `wramstack <range> [banks=..]` | RAM that holds ROM addresses, for `wramptr.py`; the RAM address is written `7E:06A2`. A cell used for records of several banks may have one line for each |

**The two views of an SA-1 cartridge.** `$00:8000` is `$C0:0000` there, so an address differs in its lower 16 bits too. Labels have the address in `$C0-$FF`. With `bank=00` (`ptrimm`, `ptr16`,
`ptrfield`) the value is read in that bank and written as `.loword(Label) & $7FFF | $8000`, and a long operand as `$8000 | (Label & $7FFF) | ((Label & $1F8000) << 1) | ((Label & $200000) << 2)`. Both follow
the label. Bank `00` shows the first 32 KB only: when a moved ROM has the target behind them, the check says so. The start address of the SA-1, a constant stored to `$2203`, and handlers
stored to `$2205`, `$2207`, `$220C` or `$220E` are found by `trace.py` (`immptr` in `code.txt`); so is the handler when the vector is a cell in RAM or I-RAM where the program builds a `JML`.
Only 16-bit stores of a constant are seen. For others write the `seed` and `ptrimm ... bank=00`, or `<` and `>` of the expression in `operands.txt` for two stores of 8 bits.

**The two processors of an SA-1 cartridge.** They run code of the same ROM, and an address can mean two cells: `$0010` is work RAM for the main processor and I-RAM for the SA-1, which both have at `$3010` too.
So the analysis follows which processor runs which code. It starts where the SA-1 comes in: the constant stored to `$2203`, the handlers for `$2205` and `$2207`, and every `seed`, `hook`, `immarg` and
`immslot` line with `cpu=sa1`. From there it goes along branches, jumps, calls, jump tables, `ijump` and `codetable` lines. All other code is the main processor's; code of the SA-1 that the main processor's code leads into is `both`.
`reloc.py` writes the result into `context.auto.txt` (`cpu=`). `python tools/snesdis.py cpu` lists it as ranges, `--why ADDRESS...` shows the way to an instruction, `--against FILE` compares it with a list of the same form, `--unclear` counts the operands that no name fits.

A test in the program that asks which processor runs it is not understood: both ways are followed. When a range got the wrong owner, look at the way (`--why`), and either add the missing `cpu=sa1` or say it in `db/cpu.txt`:

```
C1:2400-C1:2440 main      # <range> sa1|both|main: whoever leads here; the code behind is followed from here with this
window main $01           # the block of BW-RAM that this processor has at $6000 where the flow does not tell it
```

- **I-RAM names** are declared at `00:3000`-`00:37FF` in `ram.txt`. Code of the SA-1 names the same cell with `name-$3000`, or `<name` with a direct page of `$3000`. A cell without a name is `ram_003010`.
- **Code that both run** is written with a number where the operand is below `$0800`: the cell is another one for each. When the code uses it as its own work cell, a line with `in=<routine>` names it, at its address in work RAM (`7E:0010 1 step in=Copy_Block`).
- **The window at `$6000-$7FFF`** shows 8 KB of BW-RAM. The main processor chooses the block with `$2224`, the SA-1 its own with `$2225`. A constant stored there is followed like D and DB, through calls too, and
  appears as `WIN=$01` in `context.auto.txt`; `WIN=` can be written in `context.txt` and on an `entry` line. The operand gets the name of the cell in `$40-$4F`: `$6000 | name & $1FFF`. Where the block is not known, or bit 7 of `$2225` shows the
  bitmap view, the operand stays a number.
- `lint` warns of code for the SA-1 alone with an operand for work RAM or a register of the main processor: the way there, or D or DB, is wrong.

**Packed pointers.** Some games store an address as `(bank - BB) * $8000 + (address & $7FFF)`, so that a value plus a length is again a value. Their reader does `bank = BB + (value >> 15)`
and sets bit 15 of the address, except from bank `$C0` on. `BB` is mostly the bank of the table or of the file that holds the pointers: read it in the code. In the source they are `packedptr Label, $BB`, a macro.
This form names the upper half of a bank below `$C0` and the lower half of a bank from `$C0` on, and nothing before bank `BB`. With LoROM every bank is meant with its upper half, also from `$C0` on. When a moved or modified build puts the target
somewhere else, the build stops at the link and says which line of the source it is; `run=` for the file of the target keeps it in its half. A codec reports such a field with a fourth item, `"ptr24 lin=86"`
([profile.md](profile.md)), and gets the value to write from `snesdis.model.packed.value(address, BB)`.

**A bank counted from another one, and flags.** `base=D9`: the reader adds `$D9` to the third byte. `flags=$800000`: it takes the high bit for something else, "this picture is packed", and clears
it before it uses the rest as an address; `lin=C0 flags=$800000` and `base=D9 flags=$800000` say both. Each pointer keeps the flags it has. In the source they are
`bankptr Label, $D9, $800000, $000000` (and `packedptr` with the same two): the mask, and the flags of this one. An address that is before bank `BB` or needs one of these bits stops the build at the link. For
a codec: `packed.value(address, "ptr24 base=D9 flags=$800000", flags)`.

**Counted from the start of a LoROM bank.** `base=87 org=$8000`: the value is the distance from `87:8000`, bank and low word apart, and the reader adds `$87` to the one and `$8000` to the other. In the source it is
`distptr Label, $87, $8000`. A target in front of either stops the build at the link.

**Distances.** A value that is the distance from the field, or from the start of a table, has no form here. Where both ends lie in the same codec range or `unit`, it does not change when they move. Where they do
not, the bank edges between them, the sign and the size are different in every game: let the codec build the value of an edit, and put both ends in one `unit`.

A block of data that crosses a bank edge is written as two lines in `data.txt`, one for each bank: a source file ends with its bank (on LoROM every 32 KB).
Add one `unit` line over the whole block, `unit 82:FF00-83:8100`: it keeps the halves together, and a build that parts them is an error.

`unit` and `filler` also settle what equal bytes at the end of a bank are: the end of a table, or room ([relocation.md](relocation.md#1-build-moved-roms)).

## Asset manifests

`db/assets/<codec>.txt`: ranges that a codec of the game rebuilds.

```
!build {python} tools/formats/gfx/cli.py build --build-dir {build}
D0:8000-D0:C000  {build}/assets/gfx/font.bin   label=Gfx_Font
```

The build takes the file only when it equals the ROM. If the asset tree holds an edit of that codec, it takes the ROM's bytes and says
so; if not, a difference is an error. `--strict-assets`: every range must come from its file.

`--mod` is the opposite: the tree is used as it is, sizes may change, what follows moves, the checksum is set anew, and the report lists the
changes. A size change in a `fixed` file or inside a `unit`, or without room in the bank, stops the build. What ranges of the same bank gave up is room for those that grew. Files of
one bank with different `run=` do not share room: each group starts at a fixed address.

The pointers inside an edited range follow the link too. The build finds them by comparing the old bytes with the new ones, and that says nothing about what lies between the first and the
last edit: a pointer there stops the build, and it warns that a pointer in added bytes would stay a number. A codec whose files hold pointers says itself where they are, `edited_fields`
([profile.md](profile.md)); then any edit works, and pointers can be added and deleted.

`<tree>/.extracted/` records what was extracted, with a hash of the codecs. After a change of a codec, unedited files are extracted again and an edited one is a
conflict: `python tools/assettree.py status | migrate | reextract | adopt`.

## Build

```
python tools/build.py --build-dir build/x
```

| Option | |
|---|---|
| `--clean`, `-q`, `--jobs N` | |
| `--map` | also the linker map and a label file |
| `--write-src` | also write `src/`, if you keep the generated source in the repository |
| `--strict-assets`, `--no-assets` | all codec ranges from their files; none |
| `--mod [--assets DIR]` | a changed game. With `--shift` it also moves ([relocation.md](relocation.md#a-changed-game-that-moves)). `DIR` must not be `<build-dir>/assets`, where the build writes: it is refused |
| `--shift SPEC` | moved code and data ([relocation.md](relocation.md)) |
| `--moved [NAME=SPEC ...]` | several such ROMs side by side in `<build-dir>-NAME`, by default `rot=rotate` and `pad=pad=16,data=16`, or `shuffle=shuffle=1` for the second when padding moves no code for want of room; the last line, `MOVED BUILDS OK` or `FAILED`, and the exit status speak for all of them (`make moved`) |
| `--expand SIZE`, `--move FILE=BANK` | a larger ROM, a file in a new bank. A file with `run=` runs in the same mirror of the new bank (`run=8C` for bank `$CC` gives `$B0` for bank `$F0`), in its upper half, if that mirror shows no more. A `JSR` or `JMP` between a file that moves and one that stays is an error. **Not a proof:** bank numbers that are computed or stand in data are not found |

A build first removes the ROM, the shift map and the reports of the one before. A moved or modified ROM is called `<name>.unchecked.sfc` until its build has passed, and keeps that name
(as the map does, `shift-map.unchecked.tsv`) when it has not: no comparison takes it by mistake.

Exit status 0 only on `MATCH` (or `MOD BUILD OK`, `SHIFTED BUILD OK`) with a database without errors. A line with an error is left out of the build; the last line is then `BUILD NOT OK`, and says whether
the bytes match all the same. Files whose source did not change are not assembled again. Give each task its own build directory.

`python tools/show.py` prints a routine with callers, callees, addresses, widths and tier (`?`, `??`), `--refs`, all uses of a RAM address, `--list`,
`--unnamed <module>`, `--modules`. `python tools/lint.py` lists every problem in the database; warnings are shown nowhere else, so run it
always.

## Generated source

- Widths are stated: `.a8`, `.i16` after each `REP`/`SEP` and after a global label.
- Every memory operand carries its size: `z:` direct page, `a:` absolute, `f:` long.
- Labels are 24-bit; a reference through a mirror is `Label & $3FFFFF`; the bank byte of a `$C0`-`$FF` label seen through `$80`-`$BF` is `^(Label) & $3F | $80`.
- `BRK`, `COP`, `WDM` are `.byte` with the mnemonic in a comment.
- The linker takes 255 input files at most; with more than 240 source files the build assembles several as one object.
