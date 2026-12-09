SMT9_CAPTURE_STATUS MACRO overflowByte:=<>, overflowDword:=<>
    IFNB <overflowByte>
    seto overflowByte
    ENDIF
    lahf
    movzx eax, ah
    IFNB <overflowByte>
    movzx overflowDword, overflowByte
    shl overflowDword, 11
    or eax, overflowDword
    ENDIF
ENDM
