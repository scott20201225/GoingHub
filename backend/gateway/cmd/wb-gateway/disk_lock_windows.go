package main

import "syscall"

// Share mode zero denies read, write and delete opens until this handle
// closes. A nil SECURITY_ATTRIBUTES also keeps the handle out of children.
func openDiskGatewayLock(name string) (func(), error) {
	path, err := syscall.UTF16PtrFromString(name)
	if err != nil {
		return nil, err
	}
	const sharingViolation = syscall.Errno(32) // ERROR_SHARING_VIOLATION
	h, err := syscall.CreateFile(path, syscall.GENERIC_READ|syscall.GENERIC_WRITE,
		0, nil, syscall.OPEN_ALWAYS, syscall.FILE_ATTRIBUTE_NORMAL|syscall.FILE_FLAG_OPEN_REPARSE_POINT, 0)
	if err != nil {
		if err == sharingViolation {
			return nil, errDiskGatewayBusy
		}
		return nil, err
	}
	var info syscall.ByHandleFileInformation
	if err = syscall.GetFileInformationByHandle(h, &info); err == nil && info.FileAttributes&syscall.FILE_ATTRIBUTE_REPARSE_POINT != 0 {
		err = syscall.EINVAL
	}
	if err != nil {
		syscall.CloseHandle(h)
		return nil, err
	}
	return func() { syscall.CloseHandle(h) }, nil
}
