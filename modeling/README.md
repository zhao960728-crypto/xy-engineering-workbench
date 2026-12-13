# XY CAD Modeling

FreeCAD tools for XY Engineering Workbench. They take explicit geometric parameters, build editable FreeCAD parts or assemblies, export STEP, and check the saved geometry against the generated model.

## What can be modeled

- Parts from rectangular, rounded or drawn contours, folded profiles, tube sections and supported feature programs.
- Circular holes and supported slot profiles with explicit dimensions and placement.
- Assemblies with named parts, repeated instances, explicit placement and nested groups.
- STEP readback with solid count, extents, volume and surface information.

Use your own confirmed dimensions and work locally with trusted inputs.

## Run the examples

Use the Python interpreter supplied with FreeCAD 1.1 so `FreeCAD`, `Part`, `Sketcher` and `Import` are available. Set `FREECAD_PYTHON` to its path. Run from the repository root. Use an empty build directory for each run.

```bash
mkdir -p build/plate build/assembly
cp examples/plate/input.json build/plate/
cp examples/assembly/input.json build/assembly/
"$FREECAD_PYTHON" modeling/build-drawing-model.py build/plate
"$FREECAD_PYTHON" modeling/build-model-structure.py build/assembly
"$FREECAD_PYTHON" modeling/inspect-model-step.py build/plate/model.step build/plate/readback.json
```

Each builder writes `result.json` with measurements or an error message. The plate example should produce one 80 × 40 × 5 mm solid with a Ø10 mm through-hole. The assembly example should produce two instances and a `structure.zip` containing the STEP files and an assembly record.

## License

The original modeling code is available under the [workbench permission](../LICENSE) or the [original MIT license](LICENSE), at your choice. FreeCAD and its dependencies are installed separately under their respective licenses.
