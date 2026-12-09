# Copyright (C) 2020-2026 Analog Devices, Inc.
#
# SPDX short identifier: ADIBSD


from adi.rx_tx import rx, tx


class _property_remap:
    """Forward a property to the same property of another object.

    The descriptor lives on the class, so it is shared by every instance.
    With ``source_attr`` the target is looked up on the instance being read
    (``instance.<source_attr>``), so each instance reaches its own object.
    Without it every instance reaches ``dev``, the object of the instance
    created last.
    """

    def __init__(self, attr, dev, source_attr=None):
        self._dev = dev
        self._attr = attr
        self._source_attr = source_attr

    def _target(self, instance):
        if instance is not None and self._source_attr is not None:
            return getattr(instance, self._source_attr)
        return self._dev

    def __get__(self, instance, owner):
        return getattr(self._target(instance), self._attr)

    def __set__(self, instance, value):
        setattr(self._target(instance), self._attr, value)


def remap(object_source, old, new, classname, source_attr=None):
    """Remap methods to new names to different object

    ``source_attr`` names the attribute that holds ``object_source`` on each
    instance (e.g. ``"_rx2"``). Pass it when a class can have more than one
    instance, so each instance's remapped properties reach its own object.
    """

    method_list = [
        func
        for func in dir(object_source)
        if not func.startswith("__") and not func.startswith("_")
    ]
    for method in method_list:
        if old not in method:
            continue
        new_method = method.replace(old, new)
        setattr(
            classname, new_method, _property_remap(method, object_source, source_attr),
        )


class obs(rx):
    """ Buffer handling for observation devices """

    def __init__(self, ctx, obs_dev, channel_names, complex_data=True):
        self._ctx = ctx
        self._rxadc = obs_dev
        self._rx_channel_names = channel_names
        self._rx_complex_data = complex_data
        rx.__init__(self)

    def __del__(self):
        rx.__del__(self)


class tx_two(tx):
    """ Buffer Handling for secondary transmit channels """

    def __init__(self, ctx, obs_dev, channel_names, complex_data=True):
        self._ctx = ctx
        self._txdac = obs_dev
        self._tx_channel_names = channel_names
        self._tx_complex_data = complex_data
        tx.__init__(self)

    def __del__(self):
        tx.__del__(self)
