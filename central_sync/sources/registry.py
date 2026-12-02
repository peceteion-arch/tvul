"""Registru pentru adaptoarele de sursă."""

from central_sync.sources.base import BaseSourceAdapter


class SourceRegistry:
    def __init__(self):
        self._adapters: dict[str, BaseSourceAdapter] = {}

    def register(self, adapter: BaseSourceAdapter):
        if not isinstance(adapter, BaseSourceAdapter):
            raise TypeError("Adapter must be an instance of BaseSourceAdapter")

        source_key = adapter.source_key
        if not isinstance(source_key, str) or not source_key.strip():
            raise ValueError("source_key must be a non-empty string without surrounding spaces")
        if source_key != source_key.strip():
            raise ValueError(f"source_key cannot have leading or trailing spaces: '{source_key}'")
        
        source_name = adapter.source_name
        if not isinstance(source_name, str) or not source_name.strip():
            raise ValueError("source_name must be a non-empty string")
            
        source_type = adapter.source_type
        if not isinstance(source_type, str) or not source_type.strip():
            raise ValueError("source_type must be a non-empty string")

        if source_key in self._adapters:
            raise ValueError(f"Source with key '{source_key}' is already registered")

        self._adapters[source_key] = adapter

    def get(self, source_key: str) -> BaseSourceAdapter:
        if source_key not in self._adapters:
            raise KeyError(f"Source '{source_key}' not registered")
        return self._adapters[source_key]

    def list_adapters(self) -> list[BaseSourceAdapter]:
        return list(self._adapters.values())

    def __len__(self):
        return len(self._adapters)