package com.junze.penpal.ui.account

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class EmailFormatTest {
    @Test fun valid() {
        assertTrue(isValidEmailFormat("a@b.com"))
        assertTrue(isValidEmailFormat(" first.last+tag@example.co.uk "))
    }
    @Test fun invalid() {
        assertFalse(isValidEmailFormat(""))
        assertFalse(isValidEmailFormat("no-at.com"))
        assertFalse(isValidEmailFormat("a@b"))
        assertFalse(isValidEmailFormat("a@@b.com"))
        assertFalse(isValidEmailFormat("a b@c.com"))
        assertFalse(isValidEmailFormat("@b.com"))
        assertFalse(isValidEmailFormat("a@.com"))
        assertFalse(isValidEmailFormat("a@b.c"))
    }
}
