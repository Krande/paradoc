# Substitution syntax

Paradoc uses a single substitution syntax to splice computed content
into markdown:

```
${ name (.attr)? (args)? (:fmt)? }
```

| Form                                   | Meaning                                        |
|----------------------------------------|------------------------------------------------|
| `${ my_table }`                        | DB-backed table by key                         |
| `${ my_plot(width=800) }`              | DB-backed plot with display kwargs             |
| `${ eig_main.first_freq:.2f }`         | Filter attribute, scalar with format spec      |
| `${ eig_main.frequency_table }`        | Filter attribute returning a `TableView`       |
| `${ cad_main.view }`                   | Filter attribute returning a `ThreeDView`      |

Format specs are a small safe subset of Python's mini-language:
`.Nf`, `.Ne`, `.Ng`, `d`, `Nd`, `,d`, `,.Nf`, `%`, `.N%`. Anything else
is rejected at compile time.

Argument values must be literals (`str`, `int`, `float`, `bool`, `None`).
Expressions, name lookups, and function calls are not accepted —
substitutions never execute user code.

## References that resolve to nothing

An unknown name, a filter attribute that does not exist, or arguments or a format spec that do not fit leave
the reference in the output as written. Every output is written, then the build fails with the reference, its
file and the reason. The same goes for the legacy `{{name}}`.

The message gives the line of the source file as well. What can't be read as a reference at all, such as `${ a( }`
or `${ a b }`, is reported the same way; the values around it are filled in.

Text that only looks like a reference does not fail: in formulas (`$\frac{{a}}{{b}}$`, `${x}$`), code, comments,
raw LaTeX, or a branch that a condition dropped. To show one in the running text, put it in backticks or
write `\${name}`. `${}` names nothing and is printed as it is.

## Maths

A formula that starts with a brace is a formula, whatever names the document has: `${}^{14}C$`, `${{x}}$`,
`${a}$`, `${a}^2$`, `$${a}$$`. A reference inside a formula gives its value: `$m = ${ a }$`.

| Written                         | Printed, with `a` = 5                                |
|---------------------------------|------------------------------------------------------|
| `The set ${a}$`                 | the formula *a*                                      |
| `$m = ${ a }$`, `$m=${a}$`      | the formula *m = 5*                                  |
| `${ a } kg costs 3$`, `${ a }$` | `5 kg costs 3$`, `5$`                                |
| `$${ a } to $${ a }`            | `$5 to $5`                                           |
| `${a} + b$`                     | `5 + b$`, and a warning: it could be a formula too   |

With a space after the brace, as in `${ a }`, it is always the reference (`$$ ... $$` around it is display maths all
the same). For the formula in the last row, write `${{a}} + b$`.

Only a bare name can be a formula: `${a:.1f}$`, `${t(width=3)}$` and `${f.x}$` are always references.

## Block vs inline placement

A paragraph that contains nothing but a single `${...}` is treated as a
block-level substitution. Inline placement otherwise. This is what lets
the same syntax cover scalar inserts and full-block table / figure
substitution.

## Conditional text

`<!-- if name.attr -->` ... `<!-- else -->` ... `<!-- endif -->` (each on a line of its own, `not` allowed)
keeps the branch the reference's truth says, before any substitution runs. See
[Filter authoring](filters.md#conditional-text).

## Headings

A heading may hold substitutions: `# Beam ${ b1.name } {#sec:b1}`. The web reader letters the appendices from
the first appendix heading as it shows it, i.e. after substitution and without its `{#...}` attributes.

## Migrating from legacy `{{__key__}}` syntax

The previous syntax (`{{__key__}}{tbl:...}` / `{{__key__}}{plt:...}`)
still works with a deprecation warning at compile time. To rewrite a doc
tree in place:

```bash
paradoc-migrate-syntax path/to/doc/
```

The migrator is idempotent — running it twice is a no-op.
