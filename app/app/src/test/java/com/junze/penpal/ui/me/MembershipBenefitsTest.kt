package com.junze.penpal.ui.me

import com.junze.penpal.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class MembershipBenefitsTest {
    @Test fun memberShowsMemberBenefitsNotFree() {
        assertEquals(R.string.me_membership_plan_member, membershipBenefitsRes("member"))
        assertNotEquals(R.string.me_membership_plan, membershipBenefitsRes("member"))
    }
    @Test fun premiumShowsPremiumBenefits() {
        assertEquals(R.string.me_membership_plan_premium, membershipBenefitsRes("premium"))
    }
    @Test fun freeAndUnknownShowFreeBenefits() {
        assertEquals(R.string.me_membership_plan, membershipBenefitsRes("free"))
        assertEquals(R.string.me_membership_plan, membershipBenefitsRes(null))
        assertEquals(R.string.me_membership_plan, membershipBenefitsRes("bogus"))
    }
}
