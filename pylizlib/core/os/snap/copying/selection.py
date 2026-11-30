"""Select a copy strategy when live snapshot settings change."""

from pylizlib.core.os.snap.copy_strategy import CopyMetadataMode, DirectoryCopyStrategy, ExtendedMetadataCopyStrategy


def require_copy_strategy(value: object) -> DirectoryCopyStrategy:
    """Validate a proposed copy strategy without changing settings.

    Args:
        value (object): Strategy supplied to the settings.

    Returns:
        DirectoryCopyStrategy: The original strategy.

    Raises:
        TypeError: The value does not implement DirectoryCopyStrategy.
    """
    if not isinstance(value, DirectoryCopyStrategy):
        raise TypeError("copy_strategy must implement DirectoryCopyStrategy.")
    return value


def require_metadata_mode(value: object) -> CopyMetadataMode:
    """Validate a proposed copy metadata mode.

    Args:
        value (object): Mode supplied to the settings.

    Returns:
        CopyMetadataMode: The supplied enum member.

    Raises:
        TypeError: The value is not a CopyMetadataMode.
    """
    if not isinstance(value, CopyMetadataMode):
        raise TypeError("copy_metadata_mode must be a CopyMetadataMode.")
    return value


def strategy_for_metadata_mode(strategy: DirectoryCopyStrategy, mode: CopyMetadataMode) -> DirectoryCopyStrategy:
    """Apply extended metadata when the selected strategy needs a wrapper.

    Args:
        strategy (DirectoryCopyStrategy): Strategy selected for copying.
        mode (CopyMetadataMode): Current metadata mode.

    Returns:
        DirectoryCopyStrategy: The supplied strategy, wrapped once when EXTENDED requires it.
    """
    if mode is CopyMetadataMode.EXTENDED and not isinstance(strategy, ExtendedMetadataCopyStrategy):
        return ExtendedMetadataCopyStrategy(strategy)
    return strategy


def strategy_after_mode_change(strategy: object, previous_mode: CopyMetadataMode | None, new_mode: CopyMetadataMode) -> object:
    """Select the strategy to retain or replace when the metadata mode is assigned.

    Args:
        strategy (object): Current strategy, possibly unset during settings initialization.
        previous_mode (CopyMetadataMode | None): Mode before assignment, if initialized.
        new_mode (CopyMetadataMode): Validated mode being assigned.

    Returns:
        object: The current strategy, a wrapper for EXTENDED, or its delegate when returning to BASIC.
    """
    if new_mode is CopyMetadataMode.EXTENDED and isinstance(strategy, DirectoryCopyStrategy):
        return strategy_for_metadata_mode(strategy, new_mode)
    if previous_mode is CopyMetadataMode.EXTENDED and new_mode is CopyMetadataMode.BASIC and isinstance(strategy, ExtendedMetadataCopyStrategy):
        return strategy.delegate
    return strategy
