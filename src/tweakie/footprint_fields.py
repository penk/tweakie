"""Synchronize schematic symbol fields on a native KiCad footprint."""

_INSTANCE_FIELDS = {"Reference", "Value", "Footprint"}


def symbol_fields(component):
    return {name: value for name, value in component.fields.items()
            if name not in _INSTANCE_FIELDS}


def sync_symbol_fields(footprint, component, pcbnew):
    """Update symbol-owned text while preserving library fields and formatting."""
    fields = {field.GetName(): field for field in footprint.GetFields()}
    next_ordinal = max((field.GetId() for field in fields.values()), default=4) + 1
    for name, value in symbol_fields(component).items():
        existing = fields.get(name)
        if existing is not None:
            if existing.GetText() != value:
                existing.SetText(value)
        elif value:
            ordinal = getattr(pcbnew, "FIELD_T_USER", next_ordinal)
            field = pcbnew.PCB_FIELD(footprint, ordinal, name)
            field.SetLayer(pcbnew.B_Fab if footprint.IsFlipped() else pcbnew.F_Fab)
            field.SetPosition(footprint.GetPosition())
            field.SetText(value)
            field.SetVisible(False)
            footprint.Add(field)
            next_ordinal += 1
