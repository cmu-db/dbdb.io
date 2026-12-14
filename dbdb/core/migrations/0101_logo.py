"""
Move logos out of LogoMixin into a shared Logo model.

SystemVersion and Organization used to store the logo file, color, width, and
height inline. This migration creates one Logo per unique file *contents*
(SHA-256), points every SystemVersion/Organization at it, then drops the old
columns. It runs as a single transaction: if any referenced logo file is
missing from storage, it aborts and the database is left unchanged.
"""
import hashlib

import colorfield.fields
import django.db.models.deletion
import easy_thumbnails.fields
from collections import defaultdict

from django.core.files.storage import default_storage
from django.db import migrations, models

LOGO_MODELS = ('SystemVersion', 'Organization')


def populate_logos(apps, schema_editor):
    Logo = apps.get_model('core', 'Logo')

    # rows[model_name] = [(pk, file name, color, width, height), ...]
    rows = {}
    for model_name in LOGO_MODELS:
        model = apps.get_model('core', model_name)
        rows[model_name] = list(
            model.objects.exclude(logo='').exclude(logo__isnull=True).order_by('pk')
            .values_list('pk', 'logo', 'logo_color', 'logo_width', 'logo_height')
        )

    names = sorted({name for model_rows in rows.values() for _, name, *_ in model_rows})
    missing = [name for name in names if not default_storage.exists(name)]
    if missing:
        raise RuntimeError(
            f"Cannot migrate logos: {len(missing)} referenced logo file(s) are missing from storage "
            f"(MEDIA_ROOT). Restore or clear them, then re-run the migration:\n  " + "\n  ".join(missing)
        )

    # Hash each distinct file once; identical contents under different names share a Logo
    name_to_hash = {}
    for name in names:
        digest = hashlib.sha256()
        with default_storage.open(name, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b''):
                digest.update(chunk)
        name_to_hash[name] = digest.hexdigest()

    # Per hash: the first file name, plus the first non-null color/width/height seen
    info = {}
    for model_name in LOGO_MODELS:
        for _, name, color, width, height in rows[model_name]:
            digest = name_to_hash[name]
            entry = info.setdefault(digest, {'image': name, 'color1': None, 'width': None, 'height': None})
            for key, value in (('color1', color), ('width', width), ('height', height)):
                if entry[key] is None and value is not None:
                    entry[key] = value

    hash_to_logo_id = {}
    for digest, entry in info.items():
        logo = Logo.objects.create(
            hash=digest,
            image=entry['image'],
            filesize=default_storage.size(entry['image']),
            width=entry['width'],
            height=entry['height'],
            color1=entry['color1'],
        )
        hash_to_logo_id[digest] = logo.pk

    for model_name in LOGO_MODELS:
        model = apps.get_model('core', model_name)
        pks_by_logo = defaultdict(list)
        for pk, name, *_ in rows[model_name]:
            pks_by_logo[hash_to_logo_id[name_to_hash[name]]].append(pk)
        for logo_id, pks in pks_by_logo.items():
            model.objects.filter(pk__in=pks).update(logo_ref_id=logo_id)

    # Fire the deferred FK checks now; otherwise the ALTER TABLEs that follow in
    # this same transaction fail with "pending trigger events".
    schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')


def depopulate_logos(apps, schema_editor):
    Logo = apps.get_model('core', 'Logo')
    for model_name in LOGO_MODELS:
        model = apps.get_model('core', model_name)
        for logo in Logo.objects.all():
            model.objects.filter(logo_ref=logo).update(
                logo=logo.image.name,
                logo_color=logo.color1,
                logo_width=logo.width,
                logo_height=logo.height,
            )
    schema_editor.execute('SET CONSTRAINTS ALL IMMEDIATE')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0100_fix_uk_country_code'),
    ]

    operations = [
        # 1. New Logo model and a temporary FK on both models
        migrations.CreateModel(
            name='Logo',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('image', easy_thumbnails.fields.ThumbnailerField(upload_to='logos/')),
                ('hash', models.CharField(help_text='SHA-256 hash of the file contents', max_length=64, unique=True)),
                ('filesize', models.PositiveIntegerField(blank=True, help_text='File size in bytes', null=True)),
                ('width', models.IntegerField(blank=True, null=True)),
                ('height', models.IntegerField(blank=True, null=True)),
                ('color1', colorfield.fields.ColorField(blank=True, default=None, help_text='The most prominent color of the logo', image_field=None, max_length=25, null=True, samples=None)),
                ('color2', colorfield.fields.ColorField(blank=True, default=None, help_text='The second most prominent color', image_field=None, max_length=25, null=True, samples=None)),
                ('color3', colorfield.fields.ColorField(blank=True, default=None, help_text='The third most prominent color', image_field=None, max_length=25, null=True, samples=None)),
                ('description', models.TextField(blank=True, help_text="Description of the logo's appearance")),
                ('mascot', models.CharField(blank=True, db_index=True, help_text="Main object pictured in the logo (e.g. 'elephant', 'feather'), blank if the logo is only text or generic shapes", max_length=50)),
                ('created', models.DateTimeField(auto_now_add=True)),
                ('modified', models.DateTimeField(auto_now=True)),
            ],
            options={
                'ordering': ('image',),
            },
        ),
        migrations.AddField(
            model_name='organization',
            name='logo_ref',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='%(class)s_set', to='core.logo'),
        ),
        migrations.AddField(
            model_name='systemversion',
            name='logo_ref',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='%(class)s_set', to='core.logo'),
        ),

        # 2. One Logo per unique file contents; point every row at it
        migrations.RunPython(populate_logos, depopulate_logos),

        # 3. Drop the old inline columns and give the FK its final name
        migrations.RemoveField(model_name='organization', name='logo'),
        migrations.RemoveField(model_name='organization', name='logo_color'),
        migrations.RemoveField(model_name='organization', name='logo_height'),
        migrations.RemoveField(model_name='organization', name='logo_width'),
        migrations.RemoveField(model_name='systemversion', name='logo'),
        migrations.RemoveField(model_name='systemversion', name='logo_color'),
        migrations.RemoveField(model_name='systemversion', name='logo_height'),
        migrations.RemoveField(model_name='systemversion', name='logo_width'),
        migrations.RenameField(model_name='organization', old_name='logo_ref', new_name='logo'),
        migrations.RenameField(model_name='systemversion', old_name='logo_ref', new_name='logo'),
    ]
