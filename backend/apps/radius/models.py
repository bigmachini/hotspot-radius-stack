"""Unmanaged models over the standard FreeRADIUS PostgreSQL tables.

The tables are created by postgres/init/01-freeradius-schema.sql, not by Django
migrations (managed = False). FreeRADIUS reads radcheck/radreply/radusergroup/
radgroupreply and writes radacct/radpostauth.
"""
from django.db import models


class _AttrRow(models.Model):
    attribute = models.CharField(max_length=64)
    op = models.CharField(max_length=2, default=":=")
    value = models.CharField(max_length=253)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.attribute} {self.op} {self.value}"


class RadCheck(_AttrRow):
    username = models.CharField(max_length=64, db_index=True)

    class Meta:
        managed = False
        db_table = "radcheck"
        verbose_name = "check attribute"


class RadReply(_AttrRow):
    username = models.CharField(max_length=64, db_index=True)

    class Meta:
        managed = False
        db_table = "radreply"
        verbose_name = "reply attribute"


class RadGroupCheck(_AttrRow):
    groupname = models.CharField(max_length=64, db_index=True)

    class Meta:
        managed = False
        db_table = "radgroupcheck"
        verbose_name = "group check attribute"


class RadGroupReply(_AttrRow):
    groupname = models.CharField(max_length=64, db_index=True)

    class Meta:
        managed = False
        db_table = "radgroupreply"
        verbose_name = "group reply attribute"


class RadUserGroup(models.Model):
    username = models.CharField(max_length=64, db_index=True)
    groupname = models.CharField(max_length=64)
    priority = models.IntegerField(default=1)

    class Meta:
        managed = False
        db_table = "radusergroup"
        verbose_name = "user group"

    def __str__(self):
        return f"{self.username} -> {self.groupname}"


class RadAcct(models.Model):
    radacctid = models.BigAutoField(primary_key=True)
    acctsessionid = models.TextField()
    acctuniqueid = models.TextField(unique=True)
    username = models.TextField(null=True)
    realm = models.TextField(null=True)
    nasipaddress = models.GenericIPAddressField()
    nasportid = models.TextField(null=True)
    nasporttype = models.TextField(null=True)
    acctstarttime = models.DateTimeField(null=True)
    acctupdatetime = models.DateTimeField(null=True)
    acctstoptime = models.DateTimeField(null=True)
    acctinterval = models.BigIntegerField(null=True)
    acctsessiontime = models.BigIntegerField(null=True)
    acctauthentic = models.TextField(null=True)
    connectinfo_start = models.TextField(null=True)
    connectinfo_stop = models.TextField(null=True)
    acctinputoctets = models.BigIntegerField(null=True)
    acctoutputoctets = models.BigIntegerField(null=True)
    calledstationid = models.TextField(null=True)
    callingstationid = models.TextField(null=True)  # client MAC on MikroTik hotspot
    acctterminatecause = models.TextField(null=True)
    servicetype = models.TextField(null=True)
    framedprotocol = models.TextField(null=True)
    framedipaddress = models.GenericIPAddressField(null=True)

    class Meta:
        managed = False
        db_table = "radacct"
        verbose_name = "accounting session"
        ordering = ["-acctstarttime"]

    def __str__(self):
        return f"{self.username} @ {self.nasipaddress}"

    @property
    def total_bytes(self):
        return (self.acctinputoctets or 0) + (self.acctoutputoctets or 0)


class RadPostAuth(models.Model):
    id = models.BigAutoField(primary_key=True)
    username = models.TextField()
    pass_field = models.TextField(db_column="pass", null=True)
    reply = models.TextField(null=True)
    calledstationid = models.TextField(null=True)
    callingstationid = models.TextField(null=True)
    authdate = models.DateTimeField()
    class_field = models.TextField(db_column="class", null=True)

    class Meta:
        managed = False
        db_table = "radpostauth"
        verbose_name = "login attempt"
        ordering = ["-authdate"]
