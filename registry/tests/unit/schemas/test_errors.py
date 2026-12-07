from fastapi import status
from pymongo.errors import OperationFailure, PyMongoError

from registry.schemas.errors import (
    CONCURRENT_MODIFICATION_MESSAGE,
    ErrorCode,
    concurrent_modification_error,
    is_transient_transaction_error,
)
from registry_pkgs.core.exceptions import ConcurrentModificationException


def test_concurrent_modification_exception_is_not_a_value_error():
    assert not issubclass(ConcurrentModificationException, ValueError)


def test_concurrent_modification_error_is_409_with_code_and_message():
    exc = concurrent_modification_error(ConcurrentModificationException(CONCURRENT_MODIFICATION_MESSAGE))

    assert exc.status_code == status.HTTP_409_CONFLICT
    assert exc.detail == {"error": ErrorCode.CONCURRENT_MODIFICATION, "message": CONCURRENT_MODIFICATION_MESSAGE}
    assert ErrorCode.CONCURRENT_MODIFICATION == "concurrent_modification"


def test_is_transient_transaction_error_true_for_labelled_pymongo_error():
    exc = OperationFailure("WriteConflict", code=112, details={"errorLabels": ["TransientTransactionError"]})
    assert is_transient_transaction_error(exc) is True


def test_is_transient_transaction_error_false_without_label():
    assert is_transient_transaction_error(PyMongoError("boom")) is False


def test_is_transient_transaction_error_false_for_non_pymongo_exception():
    assert is_transient_transaction_error(RuntimeError("TransientTransactionError")) is False
