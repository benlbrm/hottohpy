# Project desciption

This library can be used to discuss with HootoH based stove devices

Actually tested and validated with a CMG Drum stove.

To use this library you need to have a wifi capable stove.

# Usage

```python
from hottohpy import Hottoh

stove = Hottoh(address="192.168.1.10", port=5001)
stove.connect()                      # starts a background thread
remove = stove.add_listener(lambda: print(stove.get_temperature_room_1()))
stove.set_temperature(20.5)          # queued, sent at once
stove.disconnect(timeout=5)          # waits until the connection is released
```

The wifi module accepts a single TCP connection: always call
`disconnect(timeout=...)` before opening another one.

# Tests

```shell
pip install -e . pytest
pytest tests
```

You can check example.py 
