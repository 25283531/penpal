package com.junze.penpal.ui.account

/** Local email format check so a typo is caught before a round trip
 * (and before the captcha is consumed). Deliberately simple; the
 * backend remains authoritative. */
internal fun isValidEmailFormat(email: String): Boolean {
    val trimmed = email.trim()
    if (trimmed.isEmpty() || trimmed.any { it.isWhitespace() }) return false
    val at = trimmed.indexOf('@')
    if (at <= 0 || at != trimmed.lastIndexOf('@')) return false
    val domain = trimmed.substring(at + 1)
    return domain.contains('.') && !domain.startsWith('.') && !domain.endsWith('.') &&
        domain.substringAfterLast('.').length >= 2
}
