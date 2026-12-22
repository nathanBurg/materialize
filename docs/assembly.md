# Assembly manual

A subassembly that is ready for testing or review needs a current assembly
manual section first. Build that section, or update it, as the verification
step. This is the factory check before review. The manual follows the Prusa
assembly-manual pattern. A step that cannot be physically assembled blocks
review.

The short statement of the gate is in the [README](../README.md#testing-and-simulation).
The shop bundle is a different handoff: [manufacture.md](manufacture.md).
The viewer is how you inspect the model: [Viewer](../README.md#viewer).

## Each step

Every step has all of the following:

- A CAD render of the subassembly at that step.
- Newly added parts in color.
- Those new parts exploded along the direction they are inserted, with an
  arrow on that path.
- The part list, the fastener list, and the tool list for the step.
- Glue and heat-set inserts written as their own steps. Name the adhesive or
  the insert, the seat, and the tool.

The viewer's explode pulls parts apart around their center so the stack can
be inspected. The manual explode is the insertion direction of each new part.

The render is the CAD geometry, including the clearances in that model.
Check the gap, the insertion path, and the tool reach on those solids. A
picture fails the step when the drawn gaps or paths differ from the solids.

## Insertion path

Check the insertion path where a part, fastener, or tool has to enter work
that is already assembled. A bearing with no path from the outside of the
current subassembly to its seat blocks review. The same block applies when a
retainer cannot be installed, or when the tool for that step cannot reach
the joint.

Purchased parts in the step are modeled as stand-ins, and the path check
includes those solids. Keep each stand-in with the assembly that uses it.
`examples/cam3_rig` already does this for a reference camera board, lens,
and connector on the printed mount. Do not start a component library for
these stand-ins.

## Print pauses

Leave print-pause installation out of the manual unless the assembly request
explicitly asks for a pause. Glue and heat-set inserts are steps after the
part is printed.

## Produce and store the manual

`init` creates `assemblies/rig/manual/manual.md` and a starter
`provenance.json`. Materialize has no PDF generator. Use your project's
render script or scene to render the steps from the recorded CAD revision,
lay out the images and lists in your document tool, and export `manual.pdf`.
Record the PDF hash and renderer details in the provenance file.

On the assembly pull request, add the manual as its own commit. That commit
contains:

- `manual.pdf`
- the source that regenerates that PDF from the CAD (the render script or
  scene, the camera and explode inputs, the step list, and the part,
  fastener, and tool lists)
- `provenance.json`

In the repo, those files live next to the assembly module, under `manual/`.

Run `python -m materialize snapshot` after committing, or use the
post-commit hook installed by `init --hook`. The default snapshot includes
tracked files under `assemblies/` in the history store. Start with local
history. To keep snapshots in your own R2 bucket, configure the history
backend as `r2` (see [Storage](../README.md#storage) and the
[storage guide](storage.md)).

`publish` does not upload manuals. There is no dedicated manual upload
command. If you also distribute the manual in the artifact store, copy
the files separately with your own storage tools using this convention.

```text
parts/<cad-sha>/<assembly>/manual/<pdf-sha256[:12]>/{manual.pdf,provenance.json,source/...}
```

`<cad-sha>` is the full git commit of the CAD the renders were built from.
The manual commit can be a later commit on the same request. `provenance.json`
records that CAD head so the pictures stay tied to it. Follow the same
immutability rule as `publish`: leave an existing key with different bytes
in place, and give the new PDF its own hash prefix. Skip files whose bytes already match.

| Field | Meaning |
| --- | --- |
| `assembly` | Assembly name |
| `cad_sha` | Full git HEAD of the source CAD |
| `assembly_module` | Path of the assembly module that was rendered |
| `pdf_sha256` | SHA-256 of `manual.pdf` |
| `steps` | Step ids in this PDF, and which of them were re-rendered |
| `generator` | Name and version of the renderer, when one produced the PDF |

## When the geometry changes

Re-render the steps whose geometry, order, retainers, or tool access
changed. On the new renders, check the sequence, each insertion path, the
retainers, and tool access. Ship the new PDF and source as a new manual
commit and snapshot it. If you distribute a separate copy, use the new
PDF hash in its prefix. Review stays blocked until
that check is clean.
