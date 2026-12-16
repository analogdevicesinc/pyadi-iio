from unittest.mock import MagicMock

import pytest

from adi.compat import (
    compat_libiio_v0_rx,
    compat_libiio_v0_tx,
    compat_libiio_v1_rx,
    compat_libiio_v1_tx,
)
from adi.context_manager import context_manager


class _DummyV1Rx(compat_libiio_v1_rx):
    def __init__(self):
        self._rx_stream = MagicMock()
        self._rx_buffer_mask = MagicMock()
        self._rxbuf = MagicMock()


class _DummyV1Tx(compat_libiio_v1_tx):
    def __init__(self, cyclic=False):
        self._tx_cyclic_buffer = cyclic
        self._tx_block = MagicMock()
        self._tx_buf_stream = MagicMock()
        self._tx_stream = MagicMock()
        self._tx_buffer_mask = MagicMock()
        self._txbuf = MagicMock()


class _DummyV0Rx(compat_libiio_v0_rx):
    def __init__(self):
        self._rxbuf = MagicMock()


class _DummyV0Tx(compat_libiio_v0_tx):
    def __init__(self):
        self._txbuf = MagicMock()


def test_v1_rx_destroy_buffer_clears_stream_and_mask():
    dev = _DummyV1Rx()
    dev._rx_destroy_buffer()
    assert dev._rx_stream is None
    assert dev._rx_buffer_mask is None
    assert dev._rxbuf is None


def test_v1_rx_buffered_data_cleans_up_on_error():
    dev = _DummyV1Rx()
    dev._rx_stream.__next__.side_effect = OSError("boom")
    with pytest.raises(OSError, match="boom"):
        dev._rx_buffered_data()
    assert dev._rx_stream is None
    assert dev._rx_buffer_mask is None
    assert dev._rxbuf is None


def test_v1_tx_destroy_buffer_clears_all_handles():
    dev = _DummyV1Tx(cyclic=True)
    dev._tx_destroy_buffer()
    assert dev._tx_block is None
    assert dev._tx_buf_stream is None
    assert dev._tx_stream is None
    assert dev._tx_buffer_mask is None
    assert dev._txbuf is None


def test_v1_tx_buffer_push_cleans_up_on_error():
    dev = _DummyV1Tx(cyclic=True)
    dev._tx_block.write.side_effect = OSError("tx fail")
    with pytest.raises(OSError, match="tx fail"):
        dev._tx_buffer_push(bytearray(4))
    assert dev._tx_block is None
    assert dev._tx_buf_stream is None
    assert dev._tx_stream is None
    assert dev._tx_buffer_mask is None
    assert dev._txbuf is None


def test_v1_tx_buffer_push_stream_path_and_cyclic_path():
    dev_cyclic = _DummyV1Tx(cyclic=True)
    dev_cyclic._tx_buffer_push(bytearray(4))
    dev_cyclic._tx_block.write.assert_called_once()
    dev_cyclic._tx_block.enqueue.assert_called_once_with(None, True)
    assert dev_cyclic._tx_buf_stream.started is True

    dev_stream = _DummyV1Tx(cyclic=False)
    blk = MagicMock()
    dev_stream._tx_stream.__next__.return_value = blk
    dev_stream._tx_buffer_push(bytearray(4))
    blk.write.assert_called_once()


def test_v0_destroy_buffers_clear_handles():
    rx = _DummyV0Rx()
    rx._rx_destroy_buffer()
    assert rx._rxbuf is None

    tx = _DummyV0Tx()
    tx._tx_destroy_buffer()
    assert tx._txbuf is None


def test_context_manager_close_destroys_buffers_before_ctx():
    order = []

    class _DummyCtx(context_manager):
        def __init__(self):
            self._ctx = MagicMock()

        def rx_destroy_buffer(self):
            order.append(("rx", self._ctx is not None))

        def tx_destroy_buffer(self):
            order.append(("tx", self._ctx is not None))

    obj = _DummyCtx()
    obj.close()
    assert order == [("rx", True), ("tx", True)]
    assert obj._ctx is None
